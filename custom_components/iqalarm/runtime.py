"""Home Assistant event bridge, persistence, action queue and live subscriptions."""

import asyncio
import hashlib
import hmac
import logging
import math
import time
from collections.abc import Callable
from copy import deepcopy
from datetime import timedelta
from pathlib import Path

import voluptuous as vol
from homeassistant.config_entries import SIGNAL_CONFIG_ENTRY_CHANGED
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, EVENT_STATE_CHANGED
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from .action_dispatcher import ActionDispatcher
from .button_inputs import event_time, press_types
from .clock import AlarmClock
from .const import CONTACT_ROLES, EVENT_TYPE, SIGNAL_UPDATE, Role
from .correlation_engine import CorrelationEngine
from .external_monitor import ExternalMonitor
from .iqlight_bridge import match_room_lights
from .issues import set_issue
from .models import Configuration, EventLog
from .opening_types import is_window_contact
from .store import IQAlarmStore
from .windows import WindowTracker, related_window_information

_LOGGER = logging.getLogger(__name__)
_MAINTENANCE_RETRY_SECONDS = 5
_DEVICE_SHUTDOWN_WAIT = 5
_COLLECT_SECONDS = 30
# While disarmed, these only describe what a sensor currently shows.
_OBSERVATION_EVENTS = {
    "confirmation_changed",
    "correlation_rejected",
    "grade_reached",
    "level_changed",
    "level_expired",
    "rule_confirmation",
    "sensor_available",
    "sensor_unavailable",
    "signal",
}
_PERSISTENCE_FLUSH_WAIT = 2
_PERSISTENCE_SLOW_WRITE = 10
_PERSISTENCE_SHUTDOWN_WAIT = 10
_PERSISTENCE_RETRY_SECONDS = 1
_PERSISTENCE_RETRY_MAX = 30


class IQAlarmRuntime:
    def __init__(self, hass: HomeAssistant, entry) -> None:
        self.hass = hass
        self.entry = entry
        self.store = IQAlarmStore(hass)
        self.engine = CorrelationEngine(Configuration())
        self.external = ExternalMonitor(self)
        self.dispatcher = ActionDispatcher(hass, self)
        self.clock = AlarmClock(lambda: time.time(), self._clock_jumped)
        self.simulation_override: bool | None = None
        self.generation = 0
        self.queue: asyncio.Queue[tuple[EventLog, int]] = asyncio.Queue(maxsize=200)
        self.urgent_queue: asyncio.Queue[tuple[EventLog, int]] = asyncio.Queue(maxsize=200)
        self.worker: asyncio.Task | None = None
        self.urgent_worker: asyncio.Task | None = None
        self.maintenance_task: asyncio.Task | None = None
        self.flush_task: asyncio.Task | None = None
        self.action_tasks: set[asyncio.Task] = set()
        self.urgent_tasks: set[asyncio.Task] = set()
        self.cleanup_tasks: set[asyncio.Task] = set()
        self.lock = asyncio.Lock()
        self.storage_lock = asyncio.Lock()
        self._persistence_task: asyncio.Task | None = None
        self._persistence_requested = 0
        self._persistence_saved = 0
        self._persistence_waiters: dict[asyncio.Future, int] = {}
        self._persistence_failed = False
        self._persistence_retry_wakeup = asyncio.Event()
        self.pin_lock = asyncio.Lock()
        self.cancels: list[Callable] = []
        self.stopped = False
        self._timer_running = False
        self._maintenance_after = 0.0
        self._collected_save: float | None = None
        self._saved_grade_stamp = ()
        self._saved_activity_stamp = ()
        self._published_activity_stamp = ()
        self._next_simulation = 0.0
        self._next_prune = 0.0
        self._failed_pins: dict[str | None, list[float]] = {}
        self.windows: dict[str, WindowTracker] = {}
        self._press_seen: dict[str, float] = {}
        self._button_cancels: list[Callable] = []
        self._iqlight_unsub: Callable | None = None
        self._iqlight_bound_runtime: object | None = None
        self._published_room_lights: dict[str, dict] = {}

    @property
    def config(self) -> Configuration:
        return self.engine.config

    def active_state(self, sensor, state) -> bool | None:
        if sensor.device_trigger:
            return False
        if sensor.activation_mode == "press":
            # An event's timestamp is not a persistent active state. Unknown
            # means no press yet, while unavailable is a real connection fault.
            return None if state is None or state.state == "unavailable" else False
        if sensor.entity_id.startswith(("light.", "switch.")):
            return False
        if state is None or state.state in ("unknown", "unavailable"):
            return None
        if sensor.entity_id.startswith("lock.") and state.state in ("locking", "unlocking"):
            return (
                self.engine.change_sources.get(sensor.entity_id)
                if sensor.activation_mode == "change"
                else self.engine.raw.get(sensor.entity_id)
            )
        if sensor.entity_id.startswith("lock.") and state.state == "jammed":
            return None
        value = state.attributes.get(sensor.attribute) if sensor.attribute else state.state
        if value is None:
            return None
        if sensor.active_above is not None:
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
            ):
                return None
            return value > sensor.active_above
        normalized = str(value).lower() if isinstance(value, bool) else str(value)
        if normalized in sensor.active_states:
            return True
        val_lower = normalized.lower()
        return any(val_lower == str(s).lower() for s in sensor.active_states)

    def seed(self) -> None:
        now = time.time()
        self._press_seen = {
            sensor.entity_id: max(now, event_time(self.hass.states.get(sensor.entity_id)) or now)
            for sensor in self.config.sensors.values()
            if sensor.activation_mode == "press"
        }
        for sensor in self.config.sensors.values():
            self.engine.seed(
                sensor.entity_id, self.active_state(sensor, self.hass.states.get(sensor.entity_id))
            )
        self.windows = {key: WindowTracker(window) for key, window in self.config.windows.items()}
        registry = er.async_get(self.hass)
        for sensor in self.config.sensors.values():
            record = registry.async_get(sensor.entity_id)
            if sensor.sensor_kind == "light_switch" and record and record.device_id:
                sensor.source_id = f"device:{record.device_id}"
        for window in self.config.windows.values():
            record = (
                registry.async_get(window.contact_entity_id) if window.contact_entity_id else None
            )
            sensor = self.engine.sensors[window.sensor_id]
            if record and record.device_id and sensor.source_id.startswith("window:"):
                sensor.source_id = f"device:{record.device_id}"
        self._update_windows(self.now(), seed=True)
        self._identify_windows()
        self._update_robots(seed=True)

    def _identify_windows(self, engine=None):
        """Use existing window groups and HA device classes, including user overrides."""
        engine = engine or self.engine
        registry = er.async_get(self.hass)
        known = {window.sensor_id for window in engine.config.windows.values()}
        for key, sensor in engine.config.sensors.items():
            if sensor.role != Role.ENTRY:
                continue
            state, record = self.hass.states.get(key), registry.async_get(key)
            if is_window_contact(sensor, state, record):
                known.add(key)
        engine.window_contacts = known

    def _update_robots(self, *, seed=False, engine=None):
        engine = engine or self.engine
        keys = {
            source.entity_id
            for robot in engine.config.robots.values()
            for source in robot.activities
        }
        readings = {}
        for key in keys:
            state = self.hass.states.get(key)
            if state is not None:
                readings[key] = {"state": state.state, "attributes": state.attributes}
        return engine.update_robots(readings, self.now(), seed=seed)

    def _window_states(self, window) -> dict[str, str]:
        return {
            source: (state.state if (state := self.hass.states.get(source)) else "unavailable")
            for source in window.members
        }

    def _update_windows(self, now: float, *, seed: bool = False) -> bool:
        changed = False
        for tracker in self.windows.values():
            previous = tracker.reading
            changed = tracker.update(self._window_states(tracker.window), now, seed=seed) or changed
            if not seed and previous and previous.get("available") != tracker.reading["available"]:
                self.engine._log(
                    now,
                    "sensor_available" if tracker.reading["available"] else "sensor_unavailable",
                    f"{tracker.window.name}: Verbindung wiederhergestellt"
                    if tracker.reading["available"]
                    else f"{tracker.window.name}: Keine Verbindung ({', '.join(tracker.reading['faults'])})",
                    entity_id=tracker.window.sensor_id,
                )
            if seed:
                self.engine.seed(tracker.window.sensor_id, tracker.reading["opening"])
            elif tracker.reading["opening_stable"] or (
                tracker.window.contact_entity_id and tracker.reading["opening"] is not None
            ):
                # A physical contact remains an immediate alarm input. Waiting for
                # handle codes must not discard motion arriving while positions
                # settle, nor hide real contact edges from flap diagnosis.
                source = tracker.window.sensor_id
                if tracker.reading["available"] and tracker.reading["opening"] is None:
                    if self.engine.raw.get(source) is not None:
                        self.engine._log(
                            now,
                            "window_position_ambiguous",
                            f"{tracker.window.name}: Stellung nicht eindeutig; keine erfundene Öffnung",
                            entity_id=source,
                        )
                    self.engine.raw[source] = None
                    self.engine.debouncing.pop(source, None)
                else:
                    if (
                        self.engine.raw.get(source) is None
                        and tracker.ambiguity_baseline is not None
                    ):
                        self.engine.seed(source, tracker.ambiguity_baseline)
                    self.engine.feed(source, tracker.reading["opening"], now)
                    tracker.ambiguity_baseline = None
        return changed

    async def start(self) -> None:
        await self.store.async_load()
        self.engine = CorrelationEngine(self.store.config)
        registry = er.async_get(self.hass)
        for sensor in self.config.sensors.values():
            record = registry.async_get(sensor.entity_id)
            if record and record.device_id and sensor.source_id in ("", sensor.entity_id):
                sensor.source_id = f"device:{record.device_id}"
        self.engine.sensors = self.config.all_sensors()
        self.seed()
        override = self.store.state.get("simulation_override")
        self.simulation_override = override if isinstance(override, bool) else None
        offset = self.store.state.get("clock_offset", 0)
        if self.store.state.get("profile_id") and type(offset) in (int, float):
            # Saved deadlines of an armed system belong to the corrected alarm time.
            self.clock.reset(offset if math.isfinite(offset) and offset > 0 else 0.0)
        if self.store.state:
            self.engine.restore(self.store.state, self.now())
        self.external.restore(self.store.state.get("external_monitor", {}))
        self.external.reconcile()
        await self.dispatcher.initialize()
        await self._attach_button_triggers()
        self.cancels.append(self.hass.bus.async_listen(EVENT_STATE_CHANGED, self._state_changed))
        self.cancels.append(
            async_dispatcher_connect(self.hass, "iqlight_update", self._on_iqlight_update)
        )
        self.cancels.append(
            async_dispatcher_connect(
                self.hass, SIGNAL_CONFIG_ENTRY_CHANGED, self._on_config_entry_changed
            )
        )
        self._bind_iqlight_runtime()
        self.cancels.append(
            async_track_time_interval(self.hass, self._tick, timedelta(milliseconds=100))
        )
        self.cancels.append(self.hass.bus.async_listen(EVENT_HOMEASSISTANT_STOP, self._ha_stop))
        self.worker = self.hass.async_create_background_task(
            self._action_worker(), "IQAlarm actions"
        )
        self.urgent_worker = self.hass.async_create_background_task(
            self._action_worker(urgent=True), "IQAlarm confirmed actions"
        )
        await self.flush()
        await self._flush_persistence()

    @callback
    def _state_changed(self, event) -> None:
        entity_id = event.data["entity_id"]
        sensor = self.config.sensors.get(entity_id)
        if self.stopped:
            return
        grouped = entity_id in self.config.window_members()
        robot_source = any(
            source.entity_id == entity_id
            for robot in self.config.robots.values()
            for source in robot.activities
        )
        if sensor is None and not grouped and not robot_source:
            return
        if robot_source:
            self._update_robots()
        if sensor:
            state = event.data.get("new_state")
            if sensor.device_trigger:
                return  # This source is exclusively fed by the device action callback.
            if sensor.activation_mode == "press":
                now, alarm_now = time.time(), self.now()
                self.engine.feed(entity_id, self.active_state(sensor, state), alarm_now)
                stamp = event_time(state)
                previous = self._press_seen.get(entity_id, now)
                self._press_seen[entity_id] = max(previous, stamp or previous)
                if (
                    stamp is not None
                    and stamp > previous
                    and state.attributes.get("event_type") in sensor.active_states
                    and state.attributes.get("event_type")
                    in press_types(state.attributes.get("event_types"))
                ):
                    self.engine.feed_press(entity_id, alarm_now)
                self.hass.async_create_task(self.flush(), "IQAlarm button update")
                return
            record = er.async_get(self.hass).async_get(entity_id)
            if is_window_contact(sensor, state, record):
                self.engine.window_contacts.add(entity_id)
            else:
                self.engine.window_contacts.discard(entity_id)
            self.engine.feed(entity_id, self.active_state(sensor, state), self.now())
        if grouped:
            self._update_windows(self.now())
        self.hass.async_create_task(self.flush(), "IQAlarm sensor update")

    async def _attach_button_triggers(self):
        for cancel in self._button_cancels:
            cancel()
        self._button_cancels.clear()
        if self._iqlight_unsub is not None:
            self._iqlight_unsub()
            self._iqlight_unsub = None
        self._iqlight_bound_runtime = None
        selected = [s for s in self.config.sensors.values() if s.enabled and s.device_trigger]
        if not selected:
            return
        from homeassistant.components.device_automation import trigger as device_trigger

        for sensor in selected:

            async def pressed(variables, context=None, *, source=sensor.entity_id):
                if not self.stopped:
                    self.engine.feed_press(source, self.now())
                    await self.flush()

            try:
                config = await device_trigger.async_validate_trigger_config(
                    self.hass, sensor.device_trigger
                )
                remove = await device_trigger.async_attach_trigger(
                    self.hass,
                    config,
                    pressed,
                    {
                        "domain": "iqalarm",
                        "name": sensor.name or sensor.entity_id,
                        "home_assistant_start": False,
                        "variables": {},
                        "trigger_data": {"id": sensor.entity_id, "idx": "0", "alias": None},
                    },
                )
                self._button_cancels.append(remove)
            except (HomeAssistantError, ValueError, KeyError, vol.Invalid) as error:
                self.engine.feed(sensor.entity_id, None, self.now())
                self.report(
                    "runtime_error",
                    f"Tastenauslöser nicht verfügbar: {sensor.name or sensor.entity_id}: {error}",
                )

    async def _tick(self, now) -> None:
        if self.stopped or self._timer_running:
            return
        self._timer_running = True
        try:
            windows_changed = self._update_windows(self.now())
            activity_changed = self.engine.tick(self.now())
            self.external.reconcile()
            if (
                self.engine._outbox
                or activity_changed
                or windows_changed
                or self._grade_stamp() != self._saved_grade_stamp
                or self._activity_stamp() != self._saved_activity_stamp
                or self._activity_stamp() != self._published_activity_stamp
            ):
                if self.flush_task is None or self.flush_task.done():
                    self.flush_task = self.hass.async_create_background_task(
                        self.flush(), "IQAlarm timer update"
                    )
            if (
                self._collected_save is not None
                and asyncio.get_running_loop().time() >= self._collected_save
            ):
                self._collected_save = None
                self.hass.async_create_background_task(
                    self._flush_persistence(), "IQAlarm collected state storage"
                )
            if asyncio.get_running_loop().time() >= self._maintenance_after and (
                self.maintenance_task is None or self.maintenance_task.done()
            ):
                self.maintenance_task = self.hass.async_create_background_task(
                    self._maintenance(), "IQAlarm output maintenance"
                )
        finally:
            self._timer_running = False

    async def _maintenance(self) -> None:
        try:
            if any("resume_at" in owned for owned in self.dispatcher.outputs.values()):
                await self.dispatcher.resume_outputs()
            if time.time() >= self._next_simulation:
                self._next_simulation = time.time() + 180
                await self.dispatcher.simulate(dt_util.now().hour)
            if any(
                max(v["until"], v.get("retry_at", 0)) <= time.time()
                for v in self.dispatcher.outputs.values()
            ):
                await self.dispatcher.cleanup()
                await self._flush_persistence()
            if time.time() >= self._next_prune:
                self._next_prune = time.time() + 3600
                await self.dispatcher.prune_media()
        except Exception as err:
            # The timer runs ten times per second; never turn one fault into a flood.
            self._maintenance_after = asyncio.get_running_loop().time() + _MAINTENANCE_RETRY_SECONDS
            _LOGGER.exception("IQAlarm timer failed")
            self.report("runtime_error", f"Timer/Speicherung: {err}")

    async def _ha_stop(self, event) -> None:
        await self.stop()

    async def stop(self, save: bool = True) -> None:
        if self.stopped:
            return
        self.stopped = True
        self._persistence_retry_wakeup.set()
        if self.external.task:
            self.external.task.cancel()
            await asyncio.gather(self.external.task, return_exceptions=True)
        self.generation += 1
        for cancel in self.cancels:
            cancel()
        self.cancels.clear()
        for cancel in self._button_cancels:
            cancel()
        self._button_cancels.clear()
        if self._iqlight_unsub is not None:
            self._iqlight_unsub()
            self._iqlight_unsub = None
        self._iqlight_bound_runtime = None
        if self.worker:
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)
        for task in (self.urgent_worker, self.maintenance_task, self.flush_task):
            if task:
                task.cancel()
        await asyncio.gather(
            *(
                task
                for task in (self.urgent_worker, self.maintenance_task, self.flush_task)
                if task
            ),
            return_exceptions=True,
        )
        for task in self.action_tasks:
            task.cancel()
        await asyncio.gather(*self.action_tasks, return_exceptions=True)
        for task in self.cleanup_tasks:
            task.cancel()
        await asyncio.gather(*self.cleanup_tasks, return_exceptions=True)
        # Save before talking to devices: HA may be killed while one of them hangs.
        await self._persist_at_shutdown(save)
        saved_outputs = deepcopy(self.dispatcher.outputs)
        # Turn off owned outputs at shutdown; arming/full-alarm state is retained.
        resume = (
            deepcopy(self.dispatcher.outputs)
            if self.engine.confirmed and self.engine.reactions_enabled
            else {}
        )
        await self.dispatcher.cleanup_at_shutdown(_DEVICE_SHUTDOWN_WAIT)
        if resume:
            self.dispatcher.outputs = {
                target: owned
                for target, owned in resume.items()
                if owned.get("alarm_until", owned.get("until", 0)) > time.time()
                and owned["kind"] in {"siren", "light", "switch"}
            }
        self.dispatcher.release_media_path()
        changed = saved_outputs != self.dispatcher.outputs
        await self._persist_at_shutdown(save and changed, final=True)

    async def _persist_at_shutdown(self, save: bool, *, final: bool = False) -> None:
        try:
            if save:
                async with asyncio.timeout(_PERSISTENCE_SHUTDOWN_WAIT):
                    await self.persist()
        except (HomeAssistantError, OSError, TimeoutError) as err:
            self._report_persistence_failure(err)
        finally:
            if final and self._persistence_task:
                self._persistence_task.cancel()
                await asyncio.gather(self._persistence_task, return_exceptions=True)

    def now(self) -> float:
        """Time base for everything the alarm engine decides."""
        return self.clock.now()

    @callback
    def _clock_jumped(self, seconds: float) -> None:
        _LOGGER.warning("System clock was set back by %.0f s; alarm timers continue", seconds)
        self.dispatcher.shift_deadlines(-seconds)
        self._next_simulation = min(self._next_simulation, time.time() + 180)
        self._next_prune = min(self._next_prune, time.time() + 3600)

    def _state_to_save(self, engine) -> dict:
        return {
            **deepcopy(engine.persistent_state()),
            "external_monitor": deepcopy(self.external.state),
            "simulation_override": self.simulation_override,
            "clock_offset": self.clock.offset,
        }

    @property
    def simulation_enabled(self) -> bool:
        """The switch wins over the profile default until it is set again."""
        if self.simulation_override is not None:
            return self.simulation_override
        return self.config.settings.simulation_enabled

    async def set_simulation(self, enabled: bool) -> None:
        # Deliberately no configuration change: that would discard the evidence
        # the armed engine has collected so far.
        self.simulation_override = enabled
        self.publish()
        await self._flush_persistence()
        if not enabled:
            self.dispatcher.release_simulation()
            await self.dispatcher.cleanup()

    def _grade_stamp(self):
        return tuple(
            sorted(
                (key, value.get("grade"), value.get("next_decay"))
                for key, value in self.engine.rule_grades.items()
            )
        ) + tuple(
            sorted(
                (key, value.get("grade"), value.get("next_decay"), value.get("promoted_at"))
                for key, value in self.engine.automatic_states.items()
            )
        )

    def _activity_stamp(self):
        return tuple(sorted(self.engine.activity_until.items()))

    async def persist(self) -> None:
        """Wait for this request's snapshot without cancelling the shared writer."""
        self._persistence_requested += 1
        waiter = asyncio.get_running_loop().create_future()
        self._persistence_waiters[waiter] = self._persistence_requested
        if self._persistence_task is None or self._persistence_task.done():
            self._persistence_task = self.hass.async_create_background_task(
                self._persist_pending(), "IQAlarm state storage"
            )
        try:
            await asyncio.shield(waiter)
        finally:
            self._persistence_waiters.pop(waiter, None)
            waiter.cancel()

    def _report_persistence_failure(self, err: Exception, *, slow: bool = False) -> None:
        # A burst of callers must produce one incident, not dozens of empty errors.
        if not self._persistence_failed:
            self._persistence_failed = True
            if not slow:
                set_issue(self.hass, "storage_failed", True)
            detail = f"{type(err).__name__}: {err}" if str(err) else type(err).__name__
            reason = (
                f"Zustand beim Beenden nicht gespeichert ({detail})"
                if self.stopped
                else f"Zustandsspeicherung verzögert ({detail}); Schreibvorgang läuft weiter"
                if slow
                else f"Zustand noch nicht gespeichert ({detail}); erneuter Versuch automatisch"
            )
            self.report("runtime_error", reason)

    async def _persist_pending(self) -> None:
        retry = _PERSISTENCE_RETRY_SECONDS
        try:
            while self._persistence_saved < self._persistence_requested:
                try:
                    async with self.storage_lock:
                        requested = self._persistence_requested
                        stamp = self._grade_stamp()
                        activity_stamp = self._activity_stamp()
                        write = asyncio.create_task(
                            self.store.async_save(
                                config=self.config,
                                state=self._state_to_save(self.engine),
                                outputs=deepcopy(self.dispatcher.outputs),
                            ),
                            name="IQAlarm atomic state write",
                        )
                        try:
                            # A slow write keeps running. Never start a second disk
                            # write merely because a caller stopped waiting for it.
                            done, _ = await asyncio.wait({write}, timeout=_PERSISTENCE_SLOW_WRITE)
                            if not done:
                                _LOGGER.warning("IQAlarm state storage is taking unusually long")
                                self._report_persistence_failure(TimeoutError(), slow=True)
                            await write
                        finally:
                            if not write.done():
                                write.cancel()
                            await asyncio.gather(write, return_exceptions=True)
                        self._saved_grade_stamp = stamp
                        self._saved_activity_stamp = activity_stamp
                        self._persistence_saved = requested
                    for waiter, revision in list(self._persistence_waiters.items()):
                        if revision <= requested and not waiter.done():
                            waiter.set_result(None)
                    if self._persistence_failed:
                        self._persistence_failed = False
                        set_issue(self.hass, "storage_failed", False)
                        self.report(
                            "persistence_recovered", "Zustand wieder erfolgreich gespeichert"
                        )
                    retry = _PERSISTENCE_RETRY_SECONDS
                except (HomeAssistantError, OSError, TimeoutError) as err:
                    _LOGGER.warning(
                        "IQAlarm state storage failed (%s); retrying",
                        type(err).__name__,
                        exc_info=True,
                    )
                    self._report_persistence_failure(err)
                    for waiter in self._persistence_waiters:
                        if not waiter.done():
                            waiter.set_exception(err)
                    if self.stopped:
                        return
                    try:
                        async with asyncio.timeout(retry):
                            await self._persistence_retry_wakeup.wait()
                    except TimeoutError:
                        retry = min(retry * 2, _PERSISTENCE_RETRY_MAX)
                    self._persistence_retry_wakeup.clear()
        finally:
            for waiter in self._persistence_waiters:
                if not waiter.done():
                    waiter.cancel()

    async def flush(self) -> None:
        self.external.reconcile()
        events = self.engine.drain()
        generation = self.generation
        secure_event = None
        if not events:
            self.publish()
            if (
                self._grade_stamp() != self._saved_grade_stamp
                or self._activity_stamp() != self._saved_activity_stamp
            ):
                await self._save_soon(events)
            return
        for event in events:
            self.hass.bus.async_fire(EVENT_TYPE, event.to_dict())
            if (
                self.config.rules is not None
                and event.reactions_enabled
                and event.stage_id == self.engine.baseline_stage_id
                and event.kind
                in {
                    "mode_changed",
                    "level_changed",
                    "level_expired",
                    "confirmation_changed",
                }
            ):
                secure_event = event
                continue
            if (
                event.kind
                in ("level_changed", "confirmation_changed", "rule_confirmation", "grade_reached")
                and event.stage_id != self.engine.baseline_stage_id
            ) or event.kind == "quarantined_flapping":
                if not event.reactions_enabled:
                    continue
                queue = self.urgent_queue if event.confirmed else self.queue
                if queue.full():
                    self.report(
                        "action_failed",
                        "Aktionswarteschlange voll; Ereignis im Logbuch gespeichert",
                    )
                else:
                    queue.put_nowait((event, generation))
        if (
            self.engine.reactions_enabled
            and self.engine.secure
            and (
                secure_event is not None
                or (
                    self.dispatcher.outputs
                    and any(
                        event.stage_id == self.engine.baseline_stage_id
                        and event.kind in {"level_expired", "confirmation_changed"}
                        for event in events
                    )
                )
            )
        ):
            cleanup = self.hass.async_create_background_task(
                self._secure_transition(secure_event, generation),
                "IQAlarm secure output cleanup",
            )
            self.cleanup_tasks.add(cleanup)
            cleanup.add_done_callback(self.cleanup_tasks.discard)
        self.publish()
        await self._save_soon(events)

    async def _save_soon(self, events) -> None:
        """Save armed changes at once and collect mere live observation."""
        if self.engine.reactions_enabled or any(
            event.kind not in _OBSERVATION_EVENTS for event in events
        ):
            await self._flush_persistence()
            return
        self._saved_grade_stamp = self._grade_stamp()
        self._saved_activity_stamp = self._activity_stamp()
        if self._collected_save is None:
            self._collected_save = asyncio.get_running_loop().time() + _COLLECT_SECONDS

    async def _flush_persistence(self):
        self._collected_save = None
        if (
            self._persistence_failed
            and self._persistence_task
            and not self._persistence_task.done()
        ):
            # The writer is already retrying. Record the newer state for its next
            # attempt; a broken disk must never delay a siren or disarming.
            self._persistence_requested += 1
            return
        try:
            async with asyncio.timeout(_PERSISTENCE_FLUSH_WAIT):
                await self.persist()
        except (HomeAssistantError, OSError, TimeoutError):
            # The shared writer retains dirty state and reports/retries real
            # failures. A caller's wait limit must not cancel a healthy write.
            return

    async def _secure_transition(self, event, generation):
        await self.dispatcher.cleanup(
            force=True, alarm_only=True, secure_only=True, generation=generation
        )
        if (
            event is not None
            and generation == self.generation
            and self.engine.secure
            and self.engine.reactions_enabled
            and self.engine.stage_id == event.stage_id
        ):
            await self.dispatcher.dispatch(event, generation)

    @callback
    def publish(self) -> None:
        async_dispatcher_send(self.hass, SIGNAL_UPDATE)
        self._published_activity_stamp = self._activity_stamp()

    def report(self, kind: str, reason: str) -> None:
        event = EventLog(
            time.time(),
            kind,
            self.engine.level,
            self.engine.mode.value,
            reason,
            profile_id=self.engine.evaluation_profile_id,
            profile_name=self.engine.profile.name if self.engine.profile else "",
            stage_id=self.engine.stage_id,
            stage_name=self.config.stage(self.engine.stage_id).name,
            confirmed=self.engine.confirmed,
            reactions_enabled=self.engine.reactions_enabled,
        )
        self.engine.events.appendleft(event)
        self.hass.bus.async_fire(EVENT_TYPE, event.to_dict())
        self.publish()

    async def _action_worker(self, urgent: bool = False) -> None:
        queue = self.urgent_queue if urgent else self.queue
        tasks = self.urgent_tasks if urgent else set()
        while True:
            if len(tasks) >= 16:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            event, generation = await queue.get()
            task = self.hass.async_create_background_task(
                self._dispatch_event(event, generation, queue), "IQAlarm stage actions"
            )
            self.action_tasks.add(task)
            tasks.add(task)
            task.add_done_callback(self.action_tasks.discard)
            task.add_done_callback(tasks.discard)

    async def _dispatch_event(self, event: EventLog, generation: int, queue=None) -> None:
        try:
            if generation == self.generation:
                await self.dispatcher.dispatch(event, generation)
        except Exception as err:
            _LOGGER.exception("IQAlarm stage actions failed")
            self.report("action_failed", f"Aktionsausführung: {err}")
        finally:
            (queue or self.queue).task_done()

    async def validate_code(self, code: str | None, user_id: str | None = None) -> None:
        async with self.pin_lock:
            await self._validate_code(code, user_id)

    async def _validate_code(self, code: str | None, user_id: str | None = None) -> None:
        saved = self.entry.data.get("pin_hash")
        if not saved:
            return
        if not code:
            raise HomeAssistantError("Gültige PIN erforderlich")  # Nothing was guessed.
        # Limit guessing per user. One account or automation must not be able to
        # lock everybody else out of disarming.
        now = time.monotonic()
        self._failed_pins = {
            user: recent
            for user, times in self._failed_pins.items()
            if (recent := [t for t in times if now - t < 60])
        }
        failed = self._failed_pins.setdefault(user_id, [])
        if len(failed) >= 5:
            raise HomeAssistantError("Zu viele falsche PINs; eine Minute warten")
        # Counted before hashing, so parallel requests cannot exceed the limit.
        failed.append(now)
        if len(code) > 100:
            raise HomeAssistantError("Gültige PIN erforderlich")
        salt = self.entry.data["pin_salt"]
        digest = await self.hass.async_add_executor_job(
            hashlib.pbkdf2_hmac, "sha256", code.encode(), bytes.fromhex(salt), 260000
        )
        if not hmac.compare_digest(digest.hex(), saved):
            raise HomeAssistantError("Ungültige PIN")
        self._failed_pins.pop(user_id, None)

    async def set_mode(
        self, mode: str, code: str | None = None, user_id: str | None = None
    ) -> None:
        await self.set_profile(
            None if mode in ("disarmed", "inactive") else mode, code, user_id=user_id
        )

    async def activate(self) -> None:
        """HA's generic on command selects the last usable IQAlarm profile."""
        key = self.engine.last_profile_id
        if key not in self.config.profiles or not self.config.profiles[key].reactions_enabled:
            key = next(
                (key for key, profile in self.config.profiles.items() if profile.reactions_enabled),
                None,
            )
        if key is None:
            raise ValueError("Kein Profil mit freigegebenen Aktionen vorhanden")
        await self.set_profile(key)

    async def arm_ha_mode(self, mode: str, code: str | None = None) -> None:
        """Native mode buttons select only their explicitly associated profile."""
        key = (self.config.ha_profile_ids or {}).get(mode)
        profile = self.config.profiles.get(key)
        if not profile or not profile.reactions_enabled:
            raise ValueError("Für diesen HA-Modus ein aktives IQAlarm-Profil festlegen")
        await self.set_profile(key, code)

    async def set_profile(
        self,
        profile_id: str | None,
        code: str | None = None,
        *,
        switch_active: bool = False,
        user_id: str | None = None,
    ) -> None:
        if profile_id is None:
            await self.validate_code(code, user_id)
        async with self.lock:
            was_active = self.engine.reactions_enabled
            previous_profile_id = self.engine.profile_id
            previous = (self.engine.mode, self.engine.profile_id)
            if (
                switch_active
                and was_active
                and profile_id is not None
                and profile_id != previous_profile_id
            ):
                await self.validate_code(code, user_id)
            self._identify_windows()
            self.engine.set_profile(profile_id, self.now(), switch_active=switch_active)
            changed = previous != (self.engine.mode, self.engine.profile_id)
            if changed:
                self.generation += 1
            generation = self.generation
            await self.flush()
        if changed and not self.engine.reactions_enabled:
            await self.dispatcher.cleanup(force=True, generation=generation)
            if was_active and generation == self.generation and not self.engine.reactions_enabled:
                profile = self.config.profiles.get(previous_profile_id)
                stage = self.config.stages[0]
                event = EventLog(
                    time.time(),
                    "disarmed",
                    0,
                    "inactive",
                    "Anlage deaktiviert",
                    profile_id=previous_profile_id,
                    profile_name=profile.name if profile else "",
                    stage_id=stage.id,
                    stage_name=stage.name,
                    reactions_enabled=False,
                )
                await self.dispatcher.dispatch(event, generation)
            await self._flush_persistence()

    async def update_config(self, data: dict, revision: int) -> None:
        async with self.lock:
            await self.save_config_locked(data, revision)

    async def save_config_locked(self, data: dict, revision: int) -> None:
        if self.engine.reactions_enabled:
            raise ValueError("Konfiguration nur im unscharfen Zustand änderbar")
        if revision != self.config.revision:
            raise ValueError(
                "Konfiguration wurde in einem anderen Fenster geändert. Bitte neu laden."
            )
        candidate = Configuration.from_dict(data)
        registry = er.async_get(self.hass)
        for sensor in candidate.sensors.values():
            record = registry.async_get(sensor.entity_id)
            if record and record.platform == "iqalarm":
                raise ValueError("IQAlarm-Ausgabesensoren sind keine unabhängigen Alarmeingänge")
            if record and record.device_id and sensor.source_id in ("", sensor.entity_id):
                sensor.source_id = f"device:{record.device_id}"
        for robot in candidate.robots.values():
            for source in robot.activities:
                record = registry.async_get(source.entity_id)
                if record and record.platform == "iqalarm":
                    raise ValueError("Roboter-Aktivität benötigt unabhängige Statusentitäten")
        for window in candidate.windows.values():
            if any(
                (entry := registry.async_get(source)) and entry.platform == "iqalarm"
                for source in window.members
            ):
                raise ValueError(
                    "IQAlarm-Fenster benötigen unabhängige Eingangssensoren; keine eigenen Ausgabesensoren"
                )
        candidate.revision = self.config.revision + 1
        obsolete_images = {p.image for p in self.config.floorplans.values() if p.image} - {
            p.image for p in candidate.floorplans.values() if p.image
        }
        replacement = CorrelationEngine(candidate)
        replacement.events = self.engine.events.copy()
        replacement.last_profile_id = self.engine.last_profile_id
        replacement.quarantine = {
            key: value
            for key, value in self.engine.quarantine.items()
            if key in replacement.sensors
            and not replacement.sensors[key].information_only
            and key not in replacement.grouped_inputs
            and (
                value.get("reason") != "quarantined_flapping"
                or replacement.sensors[key].role in CONTACT_ROLES
            )
        }
        for sensor in candidate.sensors.values():
            replacement.seed(
                sensor.entity_id, self.active_state(sensor, self.hass.states.get(sensor.entity_id))
            )
        self._update_robots(seed=True, engine=replacement)
        self._identify_windows(replacement)
        replacement._log(self.now(), "configuration_changed", "Konfiguration gespeichert")
        async with self.storage_lock:
            await self.store.async_save(
                config=candidate,
                state=self._state_to_save(replacement),
                outputs=deepcopy(self.dispatcher.outputs),
            )
        self.engine = replacement
        self.seed()
        self.generation += 1
        await self._attach_button_triggers()
        for event in replacement.drain():
            self.hass.bus.async_fire(EVENT_TYPE, event.to_dict())
        self.publish()
        for filename in obsolete_images:
            try:
                await self.hass.async_add_executor_job(
                    Path(self.hass.config.path(".iqalarm_floorplans", filename)).unlink, True
                )
            except OSError as err:
                self.report(
                    "runtime_error", f"Altes Grundrissbild konnte nicht entfernt werden: {err}"
                )

    async def test_level(
        self, stage: str, dry_run: bool = True, profile_id: str | None = None
    ) -> list[dict]:
        if stage != "diagnostic" and stage not in {value.id for value in self.config.stages}:
            raise ValueError("Ungültige Teststufe")
        if stage != "diagnostic" and not self.engine.stage_allowed(stage):
            raise ValueError("Diese Stufe ist im LVL-3-Testbetrieb deaktiviert")
        if profile_id is not None and profile_id not in self.config.profiles:
            raise ValueError("Unbekanntes Alarmprofil")
        profile_id = profile_id or self.engine.evaluation_profile_id
        if stage == self.config.stages[0].id and profile_id is None:
            profile_id = self.engine.last_profile_id or next(
                (key for key, p in self.config.profiles.items() if p.reactions_enabled), None
            )
        profile = self.config.profiles.get(profile_id)
        event = EventLog(
            time.time(),
            "test",
            0 if stage == "diagnostic" else self.config.stage_rank(stage),
            self.engine.mode.value,
            "Manueller Aktionstest",
            profile_id=profile_id,
            profile_name=profile.name if profile else "",
            stage_id=stage,
            stage_name="Diagnose" if stage == "diagnostic" else self.config.stage(stage).name,
            confirmed=stage != "diagnostic"
            and (
                self.config.stage(stage).requires_confirmation
                or bool(
                    self.config.alarm_escalation
                    and stage
                    in (
                        self.config.alarm_escalation.stage_id,
                        self.config.alarm_escalation.next_stage_id,
                    )
                )
            ),
            reactions_enabled=bool(profile and profile.reactions_enabled),
        )
        result = await self.dispatcher.dispatch(
            event, self.generation, dry_run=dry_run, stage=stage
        )
        self.report(
            "test",
            f"{'Trockenlauf' if dry_run else 'Realer Aktionstest'} Stufe {stage}: {len(result)} Aktionen",
        )
        await self.persist()
        return result

    def _loaded_iqlight_runtime(self):
        config_entries = getattr(self.hass, "config_entries", None)
        if config_entries is None or not hasattr(config_entries, "async_loaded_entries"):
            return None
        entries = config_entries.async_loaded_entries("iqlight")
        rt = getattr(entries[0], "runtime_data", None) if entries else None
        return None if rt is None or getattr(rt, "stopped", False) else rt

    @callback
    def _bind_iqlight_runtime(self) -> None:
        rt = self._loaded_iqlight_runtime()
        if rt is self._iqlight_bound_runtime:
            return
        if self._iqlight_unsub is not None:
            self._iqlight_unsub()
            self._iqlight_unsub = None
        self._iqlight_bound_runtime = rt
        subscribe = getattr(rt, "subscribe", None) if rt is not None else None
        if callable(subscribe):
            self._iqlight_unsub = subscribe(self._on_iqlight_update)

    @callback
    def _on_config_entry_changed(self, _change, entry) -> None:
        if self.stopped or getattr(entry, "domain", None) != "iqlight":
            return
        self._bind_iqlight_runtime()
        self._on_iqlight_update()

    @callback
    def _on_iqlight_update(self) -> None:
        if self.stopped:
            return
        if self._iqlight_room_lights(time.time(), self.now()) != self._published_room_lights:
            self.publish()

    def _iqlight_room_lights(self, real_now: float, alarm_now: float) -> dict[str, dict]:
        rt = self._loaded_iqlight_runtime()
        snapshot_fn = getattr(rt, "snapshot", None) if rt is not None else None
        if not callable(snapshot_fn):
            return {}
        try:
            iqlight_snap = snapshot_fn()
            ent_reg = er.async_get(self.hass)
            dev_reg = dr.async_get(self.hass)
            entity_areas: dict[str, str] = {}
            for eid in self.config.sensors.keys() | self.config.window_members():
                rec = ent_reg.async_get(eid)
                area = getattr(rec, "area_id", None) if rec else None
                if not area and rec and getattr(rec, "device_id", None):
                    dev = dev_reg.async_get(rec.device_id)
                    area = getattr(dev, "area_id", None) if dev else None
                if isinstance(area, str) and area:
                    entity_areas[eid] = area
            return match_room_lights(
                self.config,
                iqlight_snap,
                entity_areas=entity_areas,
                clock_offset=alarm_now - real_now,
                now=real_now,
            )
        except Exception:
            _LOGGER.debug("IQAlarm could not read IQLight state", exc_info=True)
            return {}

    def _companion_paths(self) -> dict[str, str]:
        data = getattr(self.hass, "data", None)
        panels = data.get("frontend_panels", {}) if isinstance(data, dict) else {}
        return {dom: f"/{dom}" for dom in ("iqhome", "iqlight") if dom in panels}

    def snapshot(self) -> dict:
        details = self._window_details()
        alarm_now = self.now()
        real_now = time.time()
        status = self.engine.snapshot(alarm_now)
        room_lights = self._iqlight_room_lights(real_now, alarm_now)
        self._published_room_lights = room_lights
        for room_id, light in room_lights.items():
            if room_id in status["rooms"]:
                status["rooms"][room_id]["light"] = light
        return {
            "available": True,
            "status": status,
            "external_monitor": self.external.public(),
            "config": self.config.to_dict(),
            "pin_required": bool(self.entry.data.get("pin_hash")),
            "windows": {key: tracker.reading for key, tracker in self.windows.items()},
            "window_details": details,
            "information": self._lock_information(details),
            "companion_paths": self._companion_paths(),
        }

    def _window_details(self):
        registry = er.async_get(self.hass)
        device_ids = {
            source: record.device_id if (record := registry.async_get(source)) else None
            for source in self.config.sensors.keys() | self.config.window_members()
        }
        return {
            key: [
                {
                    "entity_id": source,
                    "name": self.config.sensors[source].name or source,
                    "state": state.state
                    if (state := self.hass.states.get(source))
                    else "unavailable",
                }
                for source in sources
            ]
            for key, sources in related_window_information(self.config, device_ids).items()
        }

    def _lock_information(self, details=None):
        result = []
        for key, tracker in self.windows.items():
            if tracker.window.sensor_id in self.engine.ignored_windows:
                continue
            if tracker.window.enabled and (
                tracker.reading.get("locked") is False
                or tracker.reading.get("state") in ("unlatched", "tilt_ready")
            ):
                result.append(
                    {
                        "entity_id": tracker.window.sensor_id,
                        "name": tracker.window.name,
                        "room_id": tracker.window.room_id,
                        "window_id": key,
                        "category": "information",
                        "label": "Potenziell unsicher",
                    }
                )
        registry = er.async_get(self.hass)
        seen = set()
        claimed = self.config.window_members()
        claimed.update(
            item["entity_id"]
            for items in (self._window_details() if details is None else details).values()
            for item in items
        )
        candidates = sorted(
            self.config.sensors.values(),
            key=lambda sensor: not sensor.entity_id.startswith("lock."),
        )
        for sensor in candidates:
            if (
                not sensor.enabled
                or not sensor.information_only
                or sensor.entity_id in claimed
                or self.engine.raw.get(sensor.entity_id) is not True
            ):
                continue
            record = registry.async_get(sensor.entity_id)
            source = (
                record.device_id
                if record and record.device_id
                else sensor.source_id or sensor.entity_id
            )
            if source in seen:
                continue
            seen.add(source)
            result.append(
                {
                    "entity_id": sensor.entity_id,
                    "name": sensor.name or sensor.entity_id,
                    "room_id": sensor.room_id,
                    "category": "information",
                    "label": "Potenziell unsicher",
                }
            )
        return result
