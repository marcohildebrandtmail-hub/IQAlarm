"""Deterministic spatial/temporal state machine with raw-edge flap detection.

All timestamps are epoch seconds supplied by the caller. No timer, I/O or HA
dependency lives here. Only distinct, non-quarantined signal sources can confirm
one another. Full alarm is latched until disarming.
"""

import math
from collections import defaultdict, deque
from dataclasses import asdict, replace
from typing import Any

from .alarm_escalation import ALARM_RULE, new_alarm, restore_alarm
from .automatic_detection import AUTO_RULE, DETECTED_RULE, advance_detection
from .confirmations import grade_match, match_with_memory, memory_signature, valid_memory
from .const import (
    CHANGE_ACTIVITY_SECONDS,
    CONTACT_ROLES,
    INTERIOR_ROLES,
    MAX_EVENTS,
    PERIMETER_ROLES,
    RULE_NAMES,
    Level,
    Role,
    RunState,
)
from .distributed_detection import (
    DISTRIBUTED_DETECTED_RULE,
    DISTRIBUTED_RULE,
    advance_distributed,
)
from .grade_decay import advance_grade
from .level_rules import RuleMatch, accepts, spaces
from .models import Configuration, EventLog, Evidence, Profile
from .outside_opening import OUTSIDE_OPENING_RULE, advance_outside_openings, outside_opening_rule
from .person_detection import advance_person_detection, managed_person_rule
from .robots import evaluate_robots


class CorrelationEngine:
    """Process edges, delayed activations and timer expiry in one serial context."""

    def __init__(self, config: Configuration) -> None:
        self.config = config
        self.sensors = config.all_sensors()
        self.grouped_inputs = config.window_members()
        self.config.validate()
        self.stage_id = config.stages[0].id
        self.profile_id: str | None = None
        self.severity = Level.SECURE
        self.raw: dict[str, bool | None] = {}
        self.change_sources: dict[str, bool | None] = {}
        self.activity_until: dict[str, float] = {}
        self.last_active: dict[str, float] = {}
        self.last_triggered: dict[str, float] = {}
        self.sensor_hold: dict[str, float] = {}
        self.edges: dict[str, deque[float]] = defaultdict(lambda: deque(maxlen=101))
        self.debouncing: dict[str, float] = {}
        self.quarantine: dict[str, dict] = {}
        self.evidence: deque[Evidence] = deque(maxlen=2000)
        self.events: deque[EventLog] = deque(maxlen=MAX_EVENTS)
        self._outbox: list[EventLog] = []
        self.arming_started_at: float | None = None
        self._action_grade_levels: dict[str, int] = {}
        self.arming_until: float | None = None
        self.pending_until: float | None = None
        self.pending_chain: list[Evidence] = []
        self.breach_chain: list[Evidence] = []
        self.confirmation_rule: str | None = None
        self.pending_rule: str | None = None
        self.latched = False
        self.held_alarm: dict | None = None
        self.last_profile_id: str | None = None
        self._last_time = 0.0
        self.rule_pending: dict[str, dict] = {}
        self.rule_matches: list[RuleMatch] = []
        self.rule_confirmations: dict[str, dict] = {}
        self.rule_grades: dict[str, dict] = {}
        self.alarm_state: dict | None = None
        self.automatic_states: dict[str, dict] = {}
        self.distributed_state: dict = {}
        self.person_states: dict[str, dict] = {}
        self.outside_opening_state: dict = {}
        self._person_managed_ids: set[str] = set()
        self.robot_devices: list[dict] = []
        self.robot_paused: set[str] = set()
        self.robot_waiting: set[str] = set()
        self.robot_recovering: set[str] = set()
        self.window_contacts: set[str] = {window.sensor_id for window in config.windows.values()}
        self.ignored_windows: dict[str, dict] = {}

    @property
    def profile(self):
        if self.evaluation_profile_id:
            return self.config.profiles.get(self.evaluation_profile_id)
        if self.config.settings.observation_profile_id == "live":
            return Profile(
                name="Aus",
                reactions_enabled=False,
                action_ids=[],
                stage_targets=self.config.default_stage_targets(),
                rule_ids=list(
                    dict.fromkeys(
                        rule_id
                        for profile in self.config.profiles.values()
                        for rule_id in (
                            profile.rule_ids
                            if profile.rule_ids is not None
                            else (self.config.rules or {})
                        )
                    )
                ),
            )
        return None

    @property
    def evaluation_profile_id(self):
        if self.profile_id:
            return self.profile_id
        obs = self.config.settings.observation_profile_id
        return None if obs in (None, "live") else obs

    @property
    def mode(self):
        return RunState.ACTIVE if self.reactions_enabled else RunState.INACTIVE

    @property
    def reactions_enabled(self) -> bool:
        return bool(self.profile_id and self.profile and self.profile.reactions_enabled)

    @property
    def confirmed(self) -> bool:
        return self.severity == Level.BREACH

    @property
    def level(self) -> int:
        return self.config.stage_rank(self.stage_id)

    @property
    def baseline_stage_id(self) -> str:
        return self.config.secure_stage_id if self.profile_id else self.config.stages[0].id

    @property
    def secure(self) -> bool:
        return self.severity == Level.SECURE and self.pending_until is None

    def stage_allowed(self, stage_id: str) -> bool:
        """Apply the same temporary stage ceiling to every rule and action."""
        settings = self.config.automatic_detection
        return not (
            settings
            and settings.test_mode
            and self.config.stage_rank(stage_id)
            > self.config.stage_rank(settings.test_stage_id or settings.stage_id)
        )

    def active_rules(self):
        profile = self.profile
        if self.config.rules is None or profile is None:
            return []
        rules = [
            rule
            for key, rule in self.config.rules.items()
            if rule.enabled and (profile.rule_ids is None or key in profile.rule_ids)
        ]
        auto = self.config.automatic_detection
        if self.config.alarm_escalation:
            rules = [rule for rule in rules if self.config.stage_rank(rule.stage_id) < 4]
        if auto:
            rules = [
                rule for rule in rules if rule.stage_id not in (auto.stage_id, auto.next_stage_id)
            ]
            if profile.automatic_detection:
                rules.extend(self.automatic_rules.values())
        return [self._effective_rule(rule) for rule in rules if self.stage_allowed(rule.stage_id)]

    def _effective_rule(self, rule):
        settings = self.config.person_detection_settings
        if managed_person_rule(rule, settings, self.config.person_detection is not None):
            return replace(
                rule,
                window_seconds=settings.quiet_seconds,
                conditions=[replace(rule.conditions[0], max_age_seconds=None)],
            )
        return rule

    @property
    def automatic_rules(self):
        settings = self.config.automatic_detection
        if settings is None:
            return {}
        key = (
            settings.stage_id,
            settings.next_stage_id,
            settings.threshold,
            settings.quiet_seconds,
            settings.promote_seconds,
            settings.test_mode,
        )
        if getattr(self, "_automatic_rule_key", None) != key:
            self._automatic_rule_key = key
            self._automatic_rule_cache = settings.rules()
        return self._automatic_rule_cache

    def rule_definition(self, rule_id):
        if rule_id == ALARM_RULE and self.config.alarm_escalation:
            from .level_rules import LevelRule, RuleCondition

            return LevelRule(
                ALARM_RULE,
                "Alarm",
                self.config.alarm_escalation.stage_id,
                [RuleCondition(roles=["interior_motion"])],
            )
        if self.config.automatic_detection and rule_id == OUTSIDE_OPENING_RULE:
            return outside_opening_rule(self.config.automatic_detection)
        if self.config.automatic_detection and rule_id in (AUTO_RULE, DETECTED_RULE):
            return self.automatic_rules[rule_id]
        if self.config.automatic_detection and rule_id in (
            DISTRIBUTED_RULE,
            DISTRIBUTED_DETECTED_RULE,
        ):
            base = DETECTED_RULE if rule_id == DISTRIBUTED_DETECTED_RULE else AUTO_RULE
            return replace(self.automatic_rules[base], id=rule_id)
        rule = (self.config.rules or {}).get(rule_id)
        return self._effective_rule(rule) if rule is not None else None

    def _automatic_included(self, sensor):
        if not self.reactions_enabled:
            return False
        profile = self.profile
        if not self.config.automatic_detection or not profile or not profile.automatic_detection:
            return False
        if not sensor.enabled or sensor.information_only or sensor.entity_id in self.grouped_inputs:
            return False
        if sensor.entity_id in self.robot_mask or sensor.entity_id in self.ignored_windows:
            return False
        if sensor.role in CONTACT_ROLES:
            if not profile.contacts_enabled:
                return False
        elif sensor.role in INTERIOR_ROLES:
            if profile.motion_mode == "ignore":
                return False
        else:
            return False
        if profile.room_ids is not None and sensor.room_id not in profile.room_ids:
            return False
        if profile.sensor_ids is not None and sensor.entity_id not in profile.sensor_ids:
            window = next(
                (w for w in self.config.windows.values() if w.sensor_id == sensor.entity_id), None
            )
            if not window or not set(window.position_inputs).intersection(profile.sensor_ids):
                return False
        return bool(sensor.room_id in self.config.rooms)

    def _automatic_prerequisite(self, rule):
        settings = self.config.automatic_detection
        return bool(
            settings
            and self.profile
            and self.profile.automatic_detection
            and self.config.stage_rank(rule.stage_id)
            > self.config.stage_rank(settings.next_stage_id)
            and not (len(rule.conditions) == 1 and rule.conditions[0].event == "override")
        )

    def _detected_contexts(self, now):
        contexts = {}
        for room, state in list(self.automatic_states.items()) + [
            (room, self.distributed_state) for room in self.distributed_state.get("rooms", [])
        ]:
            at, deadline = state.get("promoted_at"), state.get("next_decay")
            if (
                type(at) not in (int, float)
                or not math.isfinite(at)
                or at > now
                or state.get("grade") != 3
                or type(deadline) not in (int, float)
                or not math.isfinite(deadline)
                or not now < deadline
            ):
                continue
            chain = state.get("chain", [])
            if not chain or any(
                item["entity_id"] not in self.sensors
                or not self._automatic_included(self.sensors[item["entity_id"]])
                or self.raw.get(item["entity_id"]) is None
                or item["entity_id"] in self.quarantine
                for item in chain
            ):
                continue
            for source_room in {room} | {item["room_id"] for item in chain}:
                contexts[source_room] = min(at, contexts.get(source_room, at))
        return contexts

    def _match_active_rule(self, rule, now):
        arguments = (
            self.config,
            rule,
            self.rule_sensors,
            self.raw,
            list(self.evidence),
            self.quarantine,
            now,
            self.rule_confirmations,
        )
        if not self._automatic_prerequisite(rule):
            return match_with_memory(*arguments, debouncing=self.debouncing)
        budget = [5000]
        for room, at in self._detected_contexts(now).items():
            match = match_with_memory(
                *arguments, debouncing=self.debouncing, required_room_id=room, search_budget=budget
            )
            if match and any(item.timestamp >= at for item in match.chain):
                return match
        return None

    def target(self, rule: str) -> str:
        if self.config.rules is not None:
            return (
                self.config.rules[rule].stage_id
                if rule in self.config.rules
                else self.baseline_stage_id
            )
        return self.profile.stage_targets[rule] if self.profile else self.config.stages[0].id

    def _time(self, now: float) -> float:
        # A wall-clock correction must never resurrect already expired evidence.
        self._last_time = max(self._last_time, now)
        return self._last_time

    def drain(self) -> list[EventLog]:
        result, self._outbox = self._outbox, []
        return result

    def _log(
        self,
        now: float,
        kind: str,
        reason: str,
        chain: list[Evidence] | None = None,
        entity_id: str | None = None,
        stage_id: str | None = None,
        confirmed: bool | None = None,
        confirmation_grade: int | None = None,
    ) -> None:
        chain = sorted(chain or [], key=lambda e: e.timestamp)
        event = EventLog(
            now,
            kind,
            self.config.stage_rank(stage_id) if stage_id is not None else self.level,
            self.mode.value,
            reason,
            chain[-1].room_id if chain else None,
            entity_id or (chain[-1].entity_id if chain else None),
            [asdict(e) for e in chain],
            profile_id=self.evaluation_profile_id,
            profile_name=self.profile.name if self.profile else "",
            stage_id=stage_id or self.stage_id,
            stage_name=self.config.stage(stage_id or self.stage_id).name,
            confirmed=self.confirmed if confirmed is None else confirmed,
            reactions_enabled=self.reactions_enabled,
            confirmation_grade=confirmation_grade,
        )
        self.events.appendleft(event)
        self._outbox.append(event)

    def seed(self, entity_id: str, active: bool | None) -> None:
        """Record current availability without creating synthetic intrusion evidence."""
        if entity_id in self.config.sensors:
            self.sensors[entity_id] = self.config.sensors[entity_id]
        sensor = self.sensors.get(entity_id)
        if sensor and sensor.activation_mode in ("change", "press"):
            self.change_sources[entity_id] = active
            self.activity_until.pop(entity_id, None)
            self.raw[entity_id] = None if active is None else False
        else:
            self.raw[entity_id] = active

    @property
    def robot_mask(self):
        return self.robot_paused | self.robot_waiting

    @property
    def rule_sensors(self):
        mask = self.robot_mask | self.ignored_windows.keys()
        return {key: sensor for key, sensor in self.sensors.items() if key not in mask}

    def update_robots(self, readings, now, *, seed=False):
        devices = evaluate_robots(self.config, readings)
        paused = {key for device in devices if device["active"] for key in device["sensors"]}
        allowed = {key for device in devices for key in device["sensors"]}
        waiting = (self.robot_waiting | (self.robot_paused - paused)) & allowed
        waiting = {key for key in waiting if self.raw.get(key) is not False and key not in paused}
        previous = self.robot_recovering | {
            device["id"] for device in self.robot_devices if device["active"]
        }
        self.robot_recovering = {
            device["id"]
            for device in devices
            if device["id"] in previous
            and not device["active"]
            and any(key in waiting for key in device["sensors"])
        }
        changed = (
            devices != self.robot_devices
            or paused != self.robot_paused
            or waiting != self.robot_waiting
        )
        self.robot_devices, self.robot_paused, self.robot_waiting = devices, paused, waiting
        self._discard_excluded_evidence()
        if changed and not seed:
            self._log(
                now,
                "robot_coverage_changed",
                "Roboter-Ausnahmen und Überwachungsrisiko aktualisiert",
                confirmed=False,
            )
            self._recompute(now)
        return changed

    def _discard_excluded_evidence(self):
        mask = self.robot_mask | self.ignored_windows.keys()
        self.evidence = deque(
            (item for item in self.evidence if item.entity_id not in mask), maxlen=2000
        )
        for key in mask:
            self.debouncing.pop(key, None)
            self.last_active.pop(key, None)
            self.last_triggered.pop(key, None)
        for values in (
            self.rule_pending,
            self.rule_confirmations,
            self.rule_grades,
            self.automatic_states,
            self.person_states,
        ):
            for key, record in list(values.items()):
                if any(item.get("entity_id") in mask for item in record.get("chain", [])):
                    del values[key]
        if any(item.entity_id in mask for item in self.pending_chain):
            self.pending_until, self.pending_chain, self.pending_rule = None, [], None

    def coverage_status(self):
        devices, affected, points = [], set(), 0
        for device in self.robot_devices:
            included = [
                key
                for key in device["sensors"]
                if self._included(self.sensors[key], respect_robots=False)
            ]
            working = device["active"] or (
                device["id"] in self.robot_recovering
                and any(key in self.robot_waiting for key in included)
            )
            paused = [key for key in included if working and key in self.robot_mask]
            if working and paused:
                points += device["risk_points"]
                affected.update(paused)
            devices.append(
                device | {"paused_sensors": paused, "waiting": working and not device["active"]}
            )
        windows = [
            {"entity_id": key, "name": self.sensors[key].name or key}
            for key in self.ignored_windows
        ]
        return {
            "current": min(3, points + len(windows)),
            "target": 3,
            "paused_sensors": sorted(affected),
            "robots": devices,
            "ignored_windows": windows,
        }

    def arm_blockers(self) -> list[str]:
        """List contact openings and unavailable inputs under the selected policy."""
        result = []
        included = [
            sensor
            for sensor in self.sensors.values()
            if self._included(sensor, respect_robots=False, respect_ignored=False)
        ]
        if self.config.rules is not None and not included:
            return ["Profil enthält keine verwendbaren Sensoren in seinen aktiven Levelregeln"]
        if (
            self.profile
            and (self.profile.room_ids is not None or self.profile.sensor_ids is not None)
            and not included
            and not any(
                sensor.enabled
                and sensor.information_only
                and (self.profile.room_ids is None or sensor.room_id in self.profile.room_ids)
                and (self.profile.sensor_ids is None or sensor.entity_id in self.profile.sensor_ids)
                for sensor in self.sensors.values()
            )
        ):
            result.append("Profil enthält keine aktivierten Sensoren in seiner Auswahl")
        for sensor in included:
            if (
                sensor.entity_id in self.quarantine
                or sensor.entity_id in self.robot_mask
                or sensor.entity_id in self.ignored_windows
            ):
                continue
            state = self.raw.get(sensor.entity_id)
            if state is None and self.config.settings.block_unavailable_on_arm:
                result.append(f"{sensor.name or sensor.entity_id}: nicht verfügbar")
            elif (
                state is True
                and sensor.role in CONTACT_ROLES
                and self.config.settings.block_open_on_arm
                and (
                    self.config.rules is None
                    or any(
                        condition.event in ("active", "override")
                        and accepts(rule, condition, sensor)
                        for rule in self.active_rules()
                        for condition in rule.conditions
                    )
                )
            ):
                result.append(f"{sensor.name or sensor.entity_id}: offen")
        return result

    def set_mode(self, mode: str, now: float, *, restore: bool = False) -> None:
        """Legacy service adapter; IDs select profiles and never define behavior."""
        self.set_profile(None if mode in ("disarmed", "inactive") else mode, now, restore=restore)

    def set_profile(
        self,
        profile_id: str | None,
        now: float,
        *,
        restore: bool = False,
        switch_active: bool = False,
    ) -> None:
        """Select an independent profile, separating analysis from output permission."""
        now = self._time(now)
        if self.alarm_state and profile_id is not None and profile_id != self.profile_id:
            raise ValueError("Alarm läuft. Anlage zuerst manuell ausschalten.")
        if profile_id is not None and profile_id not in self.config.profiles:
            raise ValueError("Unbekanntes Alarmprofil")
        profile = self.config.profiles.get(profile_id)
        if profile_id == self.profile_id:
            return
        switching = self.reactions_enabled and profile is not None
        if switching:
            if not switch_active or not profile.reactions_enabled:
                raise ValueError("Vor einem Profilwechsel zuerst entschärfen")
            if (
                not self.secure
                or self.stage_id != self.baseline_stage_id
                or self.held_alarm
                or self.rule_pending
                or (self.arming_until and self.arming_until > now)
            ):
                raise ValueError("Profilwechsel erst nach Ende der laufenden Alarmprüfung möglich")
        previous_profile, previous_ignored = self.profile_id, self.ignored_windows
        self.profile_id = profile_id
        self.ignored_windows = {}
        if self.reactions_enabled and not restore:
            self.ignored_windows = {
                key: previous_ignored[key]
                if switching
                else {
                    "since": now,
                    "source_id": sensor.source_id or key,
                    "room_id": sensor.room_id,
                }
                for key, sensor in self.sensors.items()
                if key in self.window_contacts
                and sensor.role == Role.ENTRY
                and self.raw.get(key) is True
                and (not switching or key in previous_ignored)
                and self._included(sensor, respect_ignored=False)
            }
            blockers = self.arm_blockers()
            if blockers:
                self.profile_id = previous_profile
                self.ignored_windows = previous_ignored
                raise ValueError("Scharfschalten verhindert: " + "; ".join(blockers))
        self.severity = Level.SECURE
        self.stage_id = self.baseline_stage_id
        self.latched = False
        self.held_alarm = None
        self.confirmation_rule = None
        self.pending_rule = None
        self.evidence.clear()
        self.debouncing.clear()
        if not switching:
            self.edges.clear()
        self.pending_until = None
        self.pending_chain = []
        self.breach_chain = []
        self.arming_until = None
        self.arming_started_at = None
        self._action_grade_levels.clear()
        self.rule_pending.clear()
        self.rule_confirmations.clear()
        self.rule_grades.clear()
        self.alarm_state = None
        self.automatic_states.clear()
        self.distributed_state.clear()
        self.person_states.clear()
        self.outside_opening_state.clear()
        self.rule_matches = []
        self._discard_excluded_evidence()
        if profile_id is None:
            self.quarantine.clear()
        elif self.reactions_enabled:
            self.last_profile_id = profile_id
        delay = self.config.settings.startup_delay_seconds
        if self.reactions_enabled and not restore and not switching and delay:
            self.arming_started_at = now
            self.arming_until = now + delay
        self._log(
            now,
            "profile_switched" if switching else "mode_changed",
            f"Profil: {profile.name or profile_id}" if profile else "Alarm aus; Live-Beobachtung",
        )

    def clear_quarantine(self, entity_id: str | None, now: float) -> None:
        now = self._time(now)
        targets = list(self.quarantine) if entity_id is None else [entity_id]
        for target in targets:
            if target in self.quarantine:
                del self.quarantine[target]
                self.edges.pop(target, None)
                self.evidence = deque(
                    (e for e in self.evidence if e.entity_id != target), maxlen=2000
                )
                self._log(
                    now,
                    "quarantine_cleared",
                    "Quarantäne aufgehoben; neue Signalflanke erforderlich",
                    entity_id=target,
                )
        self._recompute(now)

    def _same_space(self, first: str | None, second: str | None) -> bool:
        if first is None or second is None:
            return False
        if first == second:
            return True
        if any({first, second} == set(pair) for pair in self.config.room_connections):
            return True
        return bool(self.profile and [first, second] in self.profile.confirmation_paths)

    def _perimeter_matches(self, perimeter: Evidence, contact: Evidence) -> bool:
        sensor = self.sensors[perimeter.entity_id]
        spaces = sensor.front_of or ([sensor.room_id] if sensor.room_id else [])
        return bool(spaces and contact.room_id in spaces)

    def _fresh(self, evidence: Evidence, now: float) -> bool:
        if (
            self.profile is None
            or evidence.entity_id in self.quarantine
            or evidence.entity_id in self.robot_mask
            or evidence.entity_id in self.ignored_windows
        ):
            return False
        duration = (
            max((r.window_seconds for r in self.active_rules()), default=0)
            if self.config.rules is not None
            else (
                self.profile.perimeter_seconds
                if evidence.role in PERIMETER_ROLES
                else self.profile.correlation_seconds
            )
        )
        return 0 <= now - evidence.timestamp < duration

    def _included(self, sensor, *, respect_robots=True, respect_ignored=True) -> bool:
        """Intersect profile scopes before blockers, evidence and correlation."""
        profile = self.profile
        if respect_robots and sensor.entity_id in self.robot_mask:
            return False
        if respect_ignored and sensor.entity_id in self.ignored_windows:
            return False
        if sensor.information_only or sensor.entity_id in self.grouped_inputs:
            return False
        if not sensor.enabled or profile is None:
            return False
        if self.config.rules is not None:
            return self._automatic_included(sensor) or any(
                accepts(rule, condition, sensor)
                for rule in self.active_rules()
                if rule.id not in (AUTO_RULE, DETECTED_RULE)
                for condition in rule.conditions
            )
        if sensor.role in PERIMETER_ROLES and not profile.perimeter_enabled:
            return False
        if sensor.role in CONTACT_ROLES and not profile.contacts_enabled:
            return False
        if sensor.role in INTERIOR_ROLES and profile.motion_mode == "ignore":
            return False
        if profile.sensor_ids is not None and sensor.entity_id not in profile.sensor_ids:
            window = next(
                (w for w in self.config.windows.values() if w.sensor_id == sensor.entity_id), None
            )
            if window is None or not set(window.position_inputs).intersection(profile.sensor_ids):
                return False
        if profile.room_ids is not None:
            rooms = set(profile.room_ids)
            if sensor.role in PERIMETER_ROLES:
                spaces = set(sensor.front_of or ([sensor.room_id] if sensor.room_id else []))
                # A global perimeter belongs to every non-empty room selection.
                if not rooms or (spaces and not rooms.intersection(spaces)):
                    return False
            elif sensor.room_id not in rooms:
                return False
        return True

    def _enabled(self, sensor) -> bool:
        return self.arming_until is None and self._included(sensor)

    def _has_flap_confirmation(self, entity_id: str, now: float) -> bool:
        sensor = self.sensors[entity_id]
        source = sensor.source_id or entity_id
        for other in self.evidence:
            if other.source_id == source or not self._fresh(other, now):
                continue
            if other.role == Role.PERIMETER_CAMERA:
                candidate = Evidence(
                    entity_id, source, sensor.role, sensor.room_id, now, sensor.name
                )
                if self._perimeter_matches(other, candidate):
                    return True
            elif other.room_id == sensor.room_id:
                return True
        return False

    def feed(self, entity_id: str, active: bool | None, now: float) -> None:
        """Convert a contact's real transitions to a bounded motion activity pulse."""
        now = self._time(now)
        sensor = self.sensors.get(entity_id)
        if sensor is None:
            return
        if sensor.activation_mode == "press":
            self.change_sources[entity_id] = None if active is None else False
            if active is None:
                self.activity_until.pop(entity_id, None)
                self.last_active.pop(entity_id, None)
                self._feed_state(entity_id, None, now)
            elif self.raw.get(entity_id) is None:
                self._feed_state(entity_id, False, now)
            return
        if sensor.activation_mode != "change":
            self._feed_state(entity_id, active, now)
            return
        previous = self.change_sources.get(entity_id)
        self.change_sources[entity_id] = active
        if active is None or previous is None:
            self.activity_until.pop(entity_id, None)
            self.last_active.pop(entity_id, None)
            self._feed_state(entity_id, None if active is None else False, now)
            return
        if active == previous:
            return
        self.activity_until[entity_id] = now + CHANGE_ACTIVITY_SECONDS
        # A new physical edge refreshes activity, even during an existing pulse.
        self.raw[entity_id] = False
        self._feed_state(entity_id, True, now)

    def feed_press(self, entity_id: str, now: float) -> None:
        """Accept a verified new button event, never an actuator state."""
        sensor = self.sensors.get(entity_id)
        if not sensor or not sensor.enabled or sensor.activation_mode != "press":
            return
        now = self._time(now)
        self.change_sources[entity_id] = False
        self.activity_until[entity_id] = now + CHANGE_ACTIVITY_SECONDS
        self.raw[entity_id] = False
        self._feed_state(entity_id, True, now)

    def _feed_state(self, entity_id: str, active: bool | None, now: float) -> None:
        """Handle only meaningful raw transitions; unavailable never counts as an edge."""
        now = self._time(now)
        sensor = self.sensors.get(entity_id)
        if sensor is None:
            return
        old = self.raw.get(entity_id)
        self.raw[entity_id] = active
        if entity_id in self.ignored_windows:
            self.debouncing.pop(entity_id, None)
            self._recompute(now)
            return
        if entity_id not in self.robot_mask and (
            active is True
            or (
                old is True
                and active is False
                and sensor.activation_mode not in ("change", "press")
            )
        ):
            self.last_active[entity_id] = now
            if sensor.activation_mode not in ("change", "press"):
                if active is True and old is not True:
                    self.last_triggered[entity_id] = now
                elif old is True and active is False and entity_id in self.last_triggered:
                    duration = now - self.last_triggered[entity_id]
                    if 0.5 <= duration <= 120.0:
                        previous_hold = self.sensor_hold.get(entity_id)
                        self.sensor_hold[entity_id] = (
                            duration if previous_hold is None else min(previous_hold, duration)
                        )
        if entity_id in self.robot_waiting and active is False:
            self.robot_waiting.remove(entity_id)
            self._log(
                now,
                "robot_coverage_changed",
                "Bewegungsmelder nach Roboterbetrieb wieder bereit",
                entity_id=entity_id,
                confirmed=False,
            )
        if entity_id in self.robot_mask:
            self.debouncing.pop(entity_id, None)
            self._recompute(now)
            return
        if not sensor.enabled:
            return
        if active is None:
            self.debouncing.pop(entity_id, None)
            if old is not None:
                self._log(
                    now,
                    "sensor_unavailable",
                    f"{sensor.name or entity_id}: nicht verfügbar",
                    entity_id=entity_id,
                )
            self._recompute(now)
            return
        if old is None:
            # Restored/rediscovered states are a baseline, not independent evidence.
            self._log(
                now,
                "sensor_available",
                f"{sensor.name or entity_id}: wieder verfügbar",
                entity_id=entity_id,
            )
            self._recompute(now)
            return
        if old == active:
            return
        if sensor.information_only or entity_id in self.grouped_inputs:
            return
        if self.arming_until is not None:
            self.debouncing.pop(entity_id, None)
            self._recompute(now)
            return
        # Live observation must never isolate a contact before the system is armed.
        if self.reactions_enabled and sensor.role in CONTACT_ROLES and sensor.flap_enabled:
            changes = self.edges[entity_id]
            changes.append(now)
            while changes and now - changes[0] > sensor.flap_window:
                changes.popleft()
            if (
                len(changes) >= sensor.flap_threshold
                and entity_id not in self.quarantine
                and not self._has_flap_confirmation(entity_id, now)
            ):
                self.quarantine[entity_id] = {
                    "reason": "quarantined_flapping",
                    "since": now,
                    "transitions": len(changes),
                }
                self.debouncing.pop(entity_id, None)
                self.evidence = deque(
                    (e for e in self.evidence if e.entity_id != entity_id), maxlen=2000
                )
                if any(e.entity_id == entity_id for e in self.pending_chain):
                    self.pending_until = None
                    self.pending_chain = []
                self._log(
                    now,
                    "quarantined_flapping",
                    f"Warnung: {sensor.name or entity_id} prellt und wurde für diese Scharfschalt-Periode isoliert",
                    entity_id=entity_id,
                )
                if self._enabled(sensor):
                    self._recompute(now)
                return
        if not active:
            self.debouncing.pop(entity_id, None)
            if sensor.role in PERIMETER_ROLES and self.config.person_detection_settings:
                self._recompute(now)
            return
        if entity_id in self.quarantine or not self._enabled(sensor):
            return
        delay_ms = sensor.debounce_ms or self.config.settings.debounce_by_role.get(sensor.role, 0)
        if delay_ms:
            self.debouncing[entity_id] = now + delay_ms / 1000
        else:
            self._activate(entity_id, now)

    def _activate(self, entity_id: str, now: float) -> None:
        sensor = self.sensors[entity_id]
        if not self._enabled(sensor) or entity_id in self.quarantine:
            return
        current = Evidence(
            entity_id,
            sensor.source_id or entity_id,
            sensor.role,
            sensor.room_id,
            now,
            sensor.name or entity_id,
        )
        valid = [e for e in self.evidence if self._fresh(e, now)]
        if (
            self.config.rules is None
            and sensor.role in INTERIOR_ROLES
            and self.profile.motion_mode == "after_contact"
            and not sensor.immediate
        ):
            contacts = [e for e in valid if e.role in CONTACT_ROLES and e.role != Role.LOCK]
            if not any(self._same_space(e.room_id, current.room_id) for e in contacts):
                if contacts:
                    self._log(
                        now,
                        "correlation_rejected",
                        f"Keine Bestätigung: {current.name} im Raum {self.config.rooms[current.room_id].name} gehört nicht zum Raum oder freigegebenen Weg von {contacts[-1].name}",
                        [contacts[-1], current],
                    )
                return
        # Keep one latest activation per entity: on/off/on from one contact can
        # never provide its own second factor, even with flap protection disabled.
        self.evidence = deque((e for e in valid if e.entity_id != entity_id), maxlen=2000)
        self.evidence.append(current)
        self._log(now, "signal", f"Signal: {current.name}", [current])
        if self.config.rules is not None:
            self._recompute(now, current)
            if not self.confirmed and any(e.source_id != current.source_id for e in valid):
                self._log(
                    now,
                    "correlation_rejected",
                    "Keine höhere Bestätigung: Quellen, Raumbezug, Reihenfolge oder Zeitfenster der Levelregeln nicht erfüllt",
                    [valid[-1], current],
                )
            return
        if sensor.immediate or sensor.role in (Role.PANIC, Role.SMOKE):
            self._confirm(
                [current],
                now,
                "Einzelauslösung ausdrücklich freigegeben" if sensor.immediate else "Gefahr/Panik",
                "immediate",
            )
            return
        matches = []
        for other in reversed(self.evidence):
            rule = self._pair_rule(other, current)
            if rule:
                matches.append((self.config.stage_rank(self.target(rule)), rule, other))
        if matches:
            _, rule, other = max(matches, key=lambda match: match[0])
            self._confirm(
                [other, current],
                now,
                f"{RULE_NAMES[rule]}: {other.name} → {current.name}, Abstand {abs(current.timestamp - other.timestamp):g} s",
                rule,
            )
            return
        others = [e for e in valid if e.source_id != current.source_id]
        if others:
            self._log(
                now,
                "correlation_rejected",
                f"Keine Bestätigung: {others[-1].name} und {current.name} besitzen keine freigegebene räumliche, zeitliche und fachliche Verknüpfung",
                [others[-1], current],
            )
        self._recompute(now, current)

    def _pair_rule(self, first: Evidence, second: Evidence) -> str | None:
        if first.entity_id == second.entity_id or first.source_id == second.source_id:
            return None
        a, b = first.role, second.role
        if self.profile.perimeter_contact and (
            (a in PERIMETER_ROLES and b in CONTACT_ROLES)
            or (b in PERIMETER_ROLES and a in CONTACT_ROLES)
        ):
            perimeter, contact = (first, second) if a in PERIMETER_ROLES else (second, first)
            if (
                perimeter.role == Role.PERIMETER_CAMERA
                and perimeter.timestamp <= contact.timestamp
                and self._perimeter_matches(perimeter, contact)
            ):
                return "perimeter_contact"
        if self.profile.contact_motion and (
            (a in CONTACT_ROLES and b in INTERIOR_ROLES)
            or (b in CONTACT_ROLES and a in INTERIOR_ROLES)
        ):
            contact, motion = (first, second) if a in CONTACT_ROLES else (second, first)
            if (
                contact.role != Role.LOCK
                and self._same_space(contact.room_id, motion.room_id)
                and (
                    self.profile.motion_mode != "after_contact"
                    or contact.timestamp <= motion.timestamp
                )
            ):
                return "contact_motion"
        if (
            self.profile.multi_contact
            and a in CONTACT_ROLES
            and b in CONTACT_ROLES
            and Role.LOCK not in (a, b)
            and self._same_space(first.room_id, second.room_id)
        ):
            return "multi_contact"
        if (
            self.profile.multi_motion
            and a in INTERIOR_ROLES
            and b in INTERIOR_ROLES
            and self._same_space(first.room_id, second.room_id)
        ):
            return "multi_motion"
        return None

    def _confirm(self, chain: list[Evidence], now: float, reason: str, rule: str) -> None:
        if any(e.entity_id in self.quarantine for e in chain):
            return
        if self.target(rule) == self.config.stages[0].id:
            self._recompute(now)
            return
        if (
            self.confirmed
            and (self.latched or all(self._fresh(e, now) for e in self.breach_chain))
            and self.config.stage_rank(self.target(rule)) <= self.level
        ):
            return
        # Only a chain involving a configured entry contact gets an entry delay.
        entry = any(
            self.sensors[e.entity_id].entry_delay and e.role in CONTACT_ROLES for e in chain
        )
        duration = (
            self.profile.entry_seconds
            if entry and self.reactions_enabled and not self.confirmed
            else 0
        )
        if duration:
            deadline = now + duration
            if self.pending_until is None:
                self.pending_until = deadline
                self.pending_chain = chain
                self.pending_rule = rule
                self._set_level(
                    Level.SUSPICION, now, "Bestätigt; Eingangsverzögerung läuft", chain, "single"
                )
                self._log(now, "entry_delay", reason, chain)
            elif deadline < self.pending_until:
                self.pending_until = deadline
                self.pending_chain = chain
                self.pending_rule = rule
            return
        self.pending_until = None
        self.pending_chain = []
        self.breach_chain = chain
        self._set_level(Level.BREACH, now, reason, chain, rule)

    def _set_level(
        self,
        level: Level,
        now: float,
        reason: str,
        chain: list[Evidence] | None = None,
        rule: str | None = None,
        stage_id: str | None = None,
    ) -> None:
        rule = rule or {
            Level.PERIMETER: "perimeter",
            Level.SUSPICION: "single",
            Level.BREACH: "contact_motion",
        }.get(level)
        stage_id = stage_id or (self.target(rule) if rule else self.baseline_stage_id)
        if not self.stage_allowed(stage_id):
            return
        if (self.latched and self.config.stage_rank(stage_id) <= self.level) or (
            self.severity == level and self.stage_id == stage_id
        ):
            return
        if (
            self.config.alarm_escalation
            and self.reactions_enabled
            and stage_id == self.config.alarm_escalation.stage_id
        ):
            if self.alarm_state is None:
                self.alarm_state = new_alarm(self.config.alarm_escalation, now, chain)
            level = Level.BREACH
        previous_rank = self.level
        previous_confirmed = self.confirmed
        self.severity, self.stage_id = level, stage_id
        if level == Level.BREACH:
            self.confirmation_rule = rule
            self.latched = self.reactions_enabled and self.config.stage(stage_id).latch
            if self.latched:
                self.held_alarm = {
                    "stage_id": stage_id,
                    "rule": rule,
                    "chain": [asdict(e) for e in chain or []],
                }
        else:
            self.latched = False
        kind = "level_expired" if self.level < previous_rank else "level_changed"
        if previous_confirmed != self.confirmed:
            kind = "confirmation_changed"
        self._log(now, kind, reason, chain)

    def _advance_alarm(self, now):
        a = self.alarm_state
        settings = self.config.alarm_escalation
        if now >= a["deadline"] and self.stage_allowed(settings.next_stage_id):
            a["escalated"] = True
        stage = settings.next_stage_id if a["escalated"] else settings.stage_id
        chain = [Evidence(**item) for item in a["chain"]]
        self.rule_matches = [RuleMatch(ALARM_RULE, stage, chain, True)]
        self._set_level(
            Level.BREACH,
            now,
            "Alarm nicht manuell beendet" if a["escalated"] else "Alarm aktiv",
            chain,
            ALARM_RULE,
            stage,
        )

    def _recompute(self, now: float, current: Evidence | None = None) -> None:
        if self.config.rules is not None:
            self._recompute_rules(now)
            return
        if self.latched or self.pending_until is not None:
            return
        if self.severity == Level.BREACH:
            if self.breach_chain and all(self._fresh(e, now) for e in self.breach_chain):
                return
            if self.held_alarm and self.reactions_enabled:
                self.breach_chain = [Evidence(**e) for e in self.held_alarm["chain"]]
                self._set_level(
                    Level.BREACH,
                    now,
                    "Höhere Stufe abgelaufen; gehaltene Bestätigung bleibt aktiv",
                    self.breach_chain,
                    self.held_alarm["rule"],
                )
                return
            self.breach_chain = []
            self.confirmation_rule = None
        valid = [e for e in self.evidence if self._fresh(e, now)]
        suspects = [e for e in valid if e.role not in PERIMETER_ROLES | INTERIOR_ROLES]
        motion = [e for e in valid if e.role in INTERIOR_ROLES]
        perimeter = [e for e in valid if e.role in PERIMETER_ROLES]
        choices = [
            (
                self.config.stage_rank(self.baseline_stage_id),
                Level.SECURE,
                None,
                "Überwachung bereit; keine Bestätigung"
                if self.profile_id
                else "Anlage deaktiviert",
                [],
            )
        ]
        for signals, severity, rule in (
            (suspects, Level.SUSPICION, "single"),
            (motion, Level.SUSPICION, "motion"),
            (perimeter, Level.PERIMETER, "perimeter"),
        ):
            if signals:
                choices.append(
                    (
                        self.config.stage_rank(self.target(rule)),
                        severity,
                        rule,
                        RULE_NAMES[rule],
                        [current] if current in signals else signals[-1:],
                    )
                )
        if self.profile and any(
            0 <= now - q["since"] < self.profile.correlation_seconds
            and self._included(self.sensors[key])
            for key, q in self.quarantine.items()
            if key in self.sensors
        ):
            choices.append(
                (
                    self.config.stage_rank(self.target("flapping")),
                    Level.SUSPICION,
                    "flapping",
                    "Sensor-Prellen; keine unabhängige Bestätigung",
                    [],
                )
            )
        if any(self.raw.get(key) is None and self._included(s) for key, s in self.sensors.items()):
            choices.append(
                (
                    self.config.stage_rank(self.target("fault")),
                    Level.SUSPICION,
                    "fault",
                    "Sensor nicht verfügbar; keine Einbruchsbestätigung",
                    [],
                )
            )
        _, severity, rule, reason, chain = max(choices, key=lambda value: value[0])
        self._set_level(severity, now, reason, chain, rule)

    def _recompute_rules(self, now: float) -> None:
        if self.config.alarm_escalation and self.reactions_enabled and self.alarm_state:
            self._advance_alarm(now)
            return
        if self.held_alarm and not self.stage_allowed(self.held_alarm["stage_id"]):
            self.held_alarm = None
            self.latched = False
        if not self.stage_allowed(self.stage_id):
            self.latched = False
        rules = self.active_rules() if self.arming_until is None else []
        active_ids = {rule.id for rule in rules}
        self.rule_confirmations = {
            key: value for key, value in self.rule_confirmations.items() if key in active_ids
        }
        self.rule_grades = {
            key: value for key, value in self.rule_grades.items() if key in active_ids
        }
        matches = []
        pending = []
        for key in set(self.rule_pending) - active_ids:
            del self.rule_pending[key]
        for rule in rules:
            if rule.id in (AUTO_RULE, DETECTED_RULE):
                continue
            waiting = self.rule_pending.get(rule.id)
            if waiting:
                chain = [Evidence(**value) for value in waiting["chain"]]
                alarm = self.config.stage(rule.stage_id).requires_confirmation
                invalid = (
                    any(
                        e.entity_id in self.quarantine
                        or e.entity_id in self.robot_mask
                        or e.entity_id in self.ignored_windows
                        or self.raw.get(e.entity_id) is None
                        for e in chain
                    )
                    if alarm
                    else match_with_memory(
                        self.config,
                        rule,
                        self.rule_sensors,
                        self.raw,
                        list(self.evidence),
                        self.quarantine,
                        now,
                        self.rule_confirmations,
                        debouncing=self.debouncing,
                    )
                    is None
                )
                if invalid:
                    del self.rule_pending[rule.id]
                elif now < waiting["until"]:
                    pending.append((waiting["until"], rule, chain))
                    continue
                else:
                    matches.append(
                        RuleMatch(
                            rule.id,
                            rule.stage_id,
                            chain,
                            self.config.stage(rule.stage_id).requires_confirmation,
                        )
                    )
                    del self.rule_pending[rule.id]
                    continue
            match = self._match_active_rule(rule, now)
            if not match:
                continue
            delay = (
                rule.delay_seconds
                if self.reactions_enabled
                and (
                    not rule.entry_only
                    or any(
                        self.sensors[e.entity_id].entry_delay and e.role in CONTACT_ROLES
                        for e in match.chain
                    )
                )
                else 0
            )
            # The displayed/held match is already admitted; do not restart its delay.
            admitted = (
                self.stage_id == match.stage_id
                and self.confirmed == match.confirmed
                and self.confirmation_rule == rule.id
            )
            if delay and not admitted:
                until = now + delay
                self.rule_pending[rule.id] = {
                    "until": until,
                    "chain": [asdict(e) for e in match.chain],
                }
                pending.append((until, rule, match.chain))
                self._log(now, "entry_delay", f"{rule.name}: Verzögerung {delay:g} s", match.chain)
            else:
                matches.append(match)
        for match in matches:
            rule = self.config.rules[match.rule_id]
            if rule.confirmation_target is None:
                continue
            previous = self.rule_confirmations.get(rule.id)
            rising = (
                valid_memory(self.config, rule, previous, self.rule_sensors, self.quarantine, now)
                is None
            )
            if rule.confirmation_decay_seconds is not None:
                state, proof, rising = advance_grade(
                    self.config,
                    rule,
                    self.rule_sensors,
                    self.raw,
                    list(self.evidence),
                    self.quarantine,
                    now,
                    self.rule_grades.get(rule.id),
                    self.debouncing,
                )
                self.rule_grades[rule.id] = state
            else:
                proof = grade_match(
                    self.config,
                    rule,
                    self.rule_sensors,
                    self.raw,
                    list(self.evidence),
                    self.quarantine,
                    now,
                    self.debouncing,
                )
            if not proof or len(proof.chain) < rule.confirmation_sources:
                continue
            at = max(e.timestamp for e in proof.chain)
            previous = self.rule_confirmations.get(rule.id)
            if previous and at <= previous.get("confirmed_at", 0):
                continue
            self.rule_confirmations[rule.id] = {
                "confirmed_at": at,
                "until": at + rule.confirmation_memory_seconds,
                "chain": [asdict(e) for e in proof.chain],
                "signature": memory_signature(rule, proof.chain, self.sensors),
            }
            if rising:
                self._log(
                    now,
                    "rule_confirmation",
                    f"{rule.name}: {rule.confirmation_target}/{rule.confirmation_target} bestätigt",
                    proof.chain,
                    stage_id=rule.stage_id,
                    confirmed=proof.confirmed,
                )
        if self.held_alarm and self.reactions_enabled:
            held = self.held_alarm
            if held["rule"] in active_ids:
                matches.append(
                    RuleMatch(
                        held["rule"], held["stage_id"], [Evidence(**e) for e in held["chain"]], True
                    )
                )
        self.rule_matches = matches
        self._recompute_person_detection(now)
        matches.extend(self._recompute_automatic(now) if self.arming_until is None else [])
        self._recompute_outside_openings(now)
        baseline_rank = self.config.stage_rank(self.baseline_stage_id)
        eligible = (
            [m for m in matches if m.confirmed]
            if self.held_alarm and self.reactions_enabled
            else matches
        )
        winner = max(eligible, key=lambda m: self.config.stage_rank(m.stage_id), default=None)
        if winner and self.config.stage_rank(winner.stage_id) > baseline_rank:
            level = (
                Level.BREACH
                if winner.confirmed
                else Level.PERIMETER
                if all(e.role in PERIMETER_ROLES for e in winner.chain)
                else Level.SUSPICION
            )
            self.breach_chain = winner.chain if winner.confirmed else []
            self.pending_until = None
            self._set_level(
                level,
                now,
                f"{self.rule_definition(winner.rule_id).name}: "
                + " → ".join(e.name for e in winner.chain),
                winner.chain,
                winner.rule_id,
                winner.stage_id,
            )
            self.confirmation_rule = winner.rule_id
        else:
            self.breach_chain = []
            self.confirmation_rule = None
            self.latched = False
            self.pending_until = None
            self._set_level(
                Level.SECURE,
                now,
                "Überwachung bereit" if self.profile_id else "Anlage deaktiviert",
                stage_id=self.baseline_stage_id,
            )
        if self.reactions_enabled and self.arming_until is None:
            self._emit_grade_actions(now)
        higher = [item for item in pending if self.config.stage_rank(item[1].stage_id) > self.level]
        if higher:
            self.pending_until, pending_rule, self.pending_chain = min(
                higher, key=lambda value: value[0]
            )
            self.pending_rule = pending_rule.id
        else:
            self.pending_until, self.pending_chain, self.pending_rule = None, [], None

    def _emit_grade_actions(self, now):
        grades = {}
        for progress in self._rule_progress(now):
            stage = progress["stage_id"]
            if progress.get("target") == 3:
                grades[stage] = max(grades.get(stage, 0), progress["current"])
        for stage, current in grades.items():
            previous = self._action_grade_levels.get(stage, 0)
            if stage != self.stage_id:
                continue
            for grade in range(previous + 1, current + 1):
                if any(
                    a.enabled and a.level == stage and a.trigger == f"grade_{grade}"
                    for a in self.config.actions.values()
                ):
                    sources = [
                        p
                        for p in self._rule_progress(now)
                        if p["stage_id"] == stage and p["current"] == current
                    ]
                    chain = [Evidence(**item) for item in sources[0]["sources"]] if sources else []
                    self._log(
                        now,
                        "grade_reached",
                        f"Bestätigungsgrad {grade}/3 erreicht",
                        chain,
                        stage_id=stage,
                        confirmed=False,
                        confirmation_grade=grade,
                    )
        self._action_grade_levels = grades

    def tick(self, now: float) -> bool:
        """Advance timers even when no sensor changes state."""
        now = self._time(now)
        activity_changed = False
        for entity_id, deadline in list(self.activity_until.items()):
            if now >= deadline:
                del self.activity_until[entity_id]
                self._feed_state(entity_id, False, now)
                self.last_active.pop(entity_id, None)
                activity_changed = True
        if self.arming_until is not None and now >= self.arming_until:
            self.arming_until = None
            self.arming_started_at = None
            self.evidence.clear()
            self.debouncing.clear()
            self.edges.clear()
            # State-change pulses from the startup period are not replayed.
            for entity_id in self.activity_until:
                self.raw[entity_id] = False
                self.last_active.pop(entity_id, None)
            self.activity_until.clear()
            self._log(now, "armed", "Startverzögerung abgelaufen")
            for sensor in self.sensors.values():
                if self.raw.get(sensor.entity_id) is True and self._included(sensor):
                    self._activate(sensor.entity_id, now)
        for entity_id, deadline in list(self.debouncing.items()):
            if now >= deadline:
                del self.debouncing[entity_id]
                if self.raw.get(entity_id) is True:
                    self._activate(entity_id, now)
        if (
            self.config.rules is None
            and self.pending_until is not None
            and now >= self.pending_until
        ):
            chain, self.pending_chain = self.pending_chain, []
            self.pending_until = None
            if chain and all(e.entity_id not in self.quarantine for e in chain):
                self.breach_chain = chain
                self._set_level(
                    Level.BREACH, now, "Eingangsverzögerung abgelaufen", chain, self.pending_rule
                )
            self.pending_rule = None
        self.evidence = deque((e for e in self.evidence if self._fresh(e, now)), maxlen=2000)
        self._recompute(now)
        return activity_changed

    def _recompute_person_detection(self, now: float) -> None:
        settings = self.config.person_detection_settings
        self._person_managed_ids = set()
        if not settings or not self.reactions_enabled or self.arming_until is not None:
            self.person_states.clear()
            return
        rules = [
            r
            for r in self.active_rules()
            if managed_person_rule(r, settings, self.config.person_detection is not None)
        ]
        self._person_managed_ids = {r.id for r in rules}
        allowed = {
            key: sensor
            for key, sensor in self.rule_sensors.items()
            if sensor.role in PERIMETER_ROLES
            and sensor.enabled
            and not sensor.information_only
            and key not in self.grouped_inputs
            and any(accepts(rule, rule.conditions[0], sensor) for rule in rules)
        }
        admitted = {m.rule_id for m in self.rule_matches if m.rule_id in self._person_managed_ids}
        evidence = [
            e
            for e in self.evidence
            if e.entity_id in allowed
            and e.role in PERIMETER_ROLES
            and e.entity_id not in self.quarantine
            and any(
                r.id in admitted and accepts(r, r.conditions[0], allowed[e.entity_id])
                for r in rules
            )
        ]
        context = {
            "profile": self.profile_id,
            "revision": self.config.revision,
            "settings": asdict(settings),
            "rules": [asdict(r) for r in rules],
            "sensors": {key: asdict(sensor) for key, sensor in allowed.items()},
        }
        raw = {key: value for key, value in self.raw.items() if key not in self.quarantine}
        state = advance_person_detection(
            settings,
            evidence,
            allowed,
            raw,
            self.last_active,
            now,
            self.person_states.get("global"),
            context,
            room_connections=self.config.room_connections,
        )
        previous = self.person_states.get("global", {})
        full_since = previous.get("full_since", now)
        if (
            type(full_since) not in (int, float)
            or not math.isfinite(full_since)
            or full_since > now
        ):
            full_since = now
        state["full_since"] = (
            (
                full_since
                if previous.get("context") == context and previous.get("grade") == 3
                else now
            )
            if state["grade"] == 3
            else None
        )
        # At a shared expiry/promotion deadline, an already completed indoor
        # interval may win. Retain only one prior outdoor interval, revalidated
        # against the current sensor scope and availability (never a new bonus).
        prior_reports = [
            r for r in previous.get("reports", []) if r["role"] == Role.PERIMETER_CAMERA
        ]
        if previous.get("motion_grade"):
            prior_reports += previous.get("motion_sources", [])
        previous_until = previous.get("next_decay")
        if (
            previous.get("context") == context
            and previous.get("grade") == 3
            and type(previous_until) in (int, float)
            and previous_until <= now
            and all(
                r["entity_id"] in allowed and raw.get(r["entity_id"]) is not None
                for r in prior_reports
            )
        ):
            state["prior_full"] = {
                "since": full_since,
                "until": previous_until,
                "sources": [r["source_id"] or r["entity_id"] for r in prior_reports],
            }
        self.person_states = {"global": state}
        # These signals now have a single authoritative lifetime. The old
        # independent rule window must not keep an expired report alive.
        self.rule_matches[:] = [
            m
            for m in self.rule_matches
            if m.rule_id not in self._person_managed_ids
            or not all(e.role in PERIMETER_ROLES for e in m.chain)
        ]
        for report in state["reports"]:
            sensor = allowed[report["entity_id"]]
            rule = next(r for r in rules if accepts(r, r.conditions[0], sensor))
            item = Evidence(**{k: v for k, v in report.items() if k != "expires_at"})
            self.rule_matches.append(
                RuleMatch(
                    rule.id,
                    settings.stage_id,
                    [item],
                    False,
                    perimeter_report=True,
                    expires_at=report["expires_at"],
                )
            )

    def _recompute_outside_openings(self, now):
        settings = self.config.automatic_detection
        if (
            not settings
            or not self.reactions_enabled
            or not self.profile.automatic_detection
            or self.arming_until is not None
            or not self.config.outside_inside_links
            or not self.stage_allowed(settings.next_stage_id)
        ):
            self.outside_opening_state.clear()
            return
        outdoor = self.person_states.get("global", {})
        admitted_outdoor = outdoor.get("context", {}).get("sensors", {})
        sensors = {
            key: sensor
            for key, sensor in self.rule_sensors.items()
            if key in admitted_outdoor or self._automatic_included(sensor)
        }
        contacts = {
            item.entity_id: item
            for item in self.evidence
            if item.entity_id in sensors
            and item.role in CONTACT_ROLES
            and self._automatic_included(sensors[item.entity_id])
            and item.entity_id not in self.quarantine
            and self.raw.get(item.entity_id) is not None
        }
        context = {
            "profile": self.profile_id,
            "revision": self.config.revision,
            "links": [list(pair) for pair in self.config.outside_inside_links],
            "connections": [list(pair) for pair in self.config.room_connections],
            "settings": asdict(settings),
            "outdoor_context": outdoor.get("context"),
        }
        self.outside_opening_state = advance_outside_openings(
            self.config,
            context,
            outdoor,
            contacts,
            sensors,
            self.raw,
            self.quarantine,
            now,
            self.outside_opening_state,
        )
        for room, record in self.outside_opening_state["openings"].items():
            self.rule_matches.append(
                RuleMatch(
                    OUTSIDE_OPENING_RULE,
                    settings.next_stage_id,
                    [Evidence(**item) for item in record["chain"]],
                    False,
                    room_id=room,
                    expires_at=record["until"],
                )
            )

    def _person_progress(self):
        settings = self.config.person_detection_settings
        state = self.person_states.get("global", {})
        if not settings or not self.reactions_enabled or not state.get("grade"):
            return []
        reports = [r for r in state["reports"] if r["role"] == Role.PERIMETER_CAMERA]
        motion = [r for r in state["reports"] if r["role"] == Role.PERIMETER_SENSOR]
        sources = reports + state["motion_sources"]
        return [
            {
                "rule_id": "person:global",
                "name": "Außenbewegung & Personenerkennung"
                if state["motion_grade"]
                else "Personenerkennung außen",
                "stage_id": settings.stage_id,
                "room_id": None,
                "current": state["grade"],
                "target": 3,
                "thresholds": settings.thresholds,
                "complete": state["grade"] == 3,
                "remembered": False,
                "next_decay": state["next_decay"],
                "until": None,
                "person_reports": reports,
                "motion_reports": motion,
                "camera_grade": state["camera_grade"],
                "motion_grade": state["motion_grade"],
                "sources": [{k: v for k, v in r.items() if k != "expires_at"} for r in sources],
            }
        ]

    def _recompute_automatic(self, now: float) -> list[RuleMatch]:
        settings = self.config.automatic_detection
        if (
            not settings
            or not self.profile
            or not self.profile.automatic_detection
            or not self.reactions_enabled
        ):
            self.automatic_states.clear()
            self.distributed_state.clear()
            return []
        sensors = {
            key: sensor
            for key, sensor in self.rule_sensors.items()
            if self._automatic_included(sensor)
            and self.raw.get(key) is not None
            and key not in self.quarantine
        }
        evidence = [item for item in self.evidence if item.entity_id in sensors]
        rule = self.automatic_rules[AUTO_RULE]
        if self.profile.motion_mode == "after_contact":
            contacts = [item for item in evidence if item.role in (Role.ENTRY, Role.GLASS)]
            doors = {frozenset(pair) for pair in self.config.room_connections}
            evidence = [
                item
                for item in evidence
                if item.role not in INTERIOR_ROLES
                or any(
                    contact.timestamp <= item.timestamp
                    and item.timestamp - contact.timestamp < rule.window_seconds
                    and (
                        contact.room_id == item.room_id
                        or frozenset((contact.room_id, item.room_id)) in doors
                    )
                    for contact in contacts
                )
            ]
        context = {
            "profile": self.evaluation_profile_id,
            "revision": self.config.revision,
            "settings": asdict(settings),
            "connections": [list(pair) for pair in self.config.room_connections],
        }
        matches, states = [], {}
        # Every admitted interior source has its own room state. Compare all
        # previously seen edges so an old distant report cannot act as a fourth
        # sensor, while a genuinely new independent one can confirm indoor 3/3.
        seen = {}
        for previous in self.automatic_states.values():
            for key, at in previous.get("seen", {}).items():
                seen[key] = max(at, seen.get(key, -1))
        additional = [item for item in evidence if item.timestamp > seen.get(item.entity_id, -1)]
        cold_evidence = None
        confirmed_proofs = set()
        for room_id in self.config.rooms:
            if room_id not in self.automatic_states and not any(
                item.room_id == room_id for item in evidence
            ):
                continue
            scope = {room_id} | {
                other for pair in self.config.room_connections if room_id in pair for other in pair
            }
            scoped = {key: sensor for key, sensor in sensors.items() if sensor.room_id in scope}
            previous = self.automatic_states.get(room_id)
            if previous and previous.get("context") != context:
                previous = None
            if previous is None and cold_evidence is None:
                # A newly visited room may borrow a still-valid neighbor proof,
                # but not replay an already consumed and decayed old report.
                retained = set()
                for old_room, old in self.automatic_states.items():
                    if old.get("context") != context or not old.get("grade"):
                        continue
                    old_scope = {old_room} | {
                        other
                        for pair in self.config.room_connections
                        if old_room in pair
                        for other in pair
                    }
                    old_sensors = {
                        key: sensor
                        for key, sensor in sensors.items()
                        if sensor.room_id in old_scope
                    }
                    _, live, _ = advance_grade(
                        self.config,
                        rule,
                        old_sensors,
                        self.raw,
                        [],
                        self.quarantine,
                        now,
                        old,
                        self.debouncing,
                        required_room_id=old_room,
                    )
                    if live:
                        retained.update((item.entity_id, item.timestamp) for item in live.chain)
                cold_evidence = [
                    item
                    for item in evidence
                    if item.timestamp > seen.get(item.entity_id, -1)
                    or (item.entity_id, item.timestamp) in retained
                ]
            state, match = advance_detection(
                self.config,
                settings,
                room_id,
                scoped,
                self.raw,
                [
                    item
                    for item in (evidence if previous is not None else cold_evidence)
                    if item.entity_id in scoped
                ],
                self.quarantine,
                now,
                previous,
                self.debouncing,
                rule=rule,
                additional_evidence=additional,
                outdoor_bonus=self.person_states.get("global"),
            )
            if previous is None:
                # Remember excluded old reports as consumed too; otherwise the
                # next update would feed them back as seemingly fresh evidence.
                for item in evidence:
                    if item.entity_id in scoped:
                        state["seen"][item.entity_id] = max(
                            item.timestamp, state["seen"].get(item.entity_id, -1)
                        )
            state["context"] = context
            states[room_id] = state
            if match:
                matches.append(match)
                if state["grade"] == 3 and (not previous or previous.get("grade") != 3):
                    proof_id = tuple(
                        sorted((item.source_id, item.timestamp) for item in match.chain)
                    )
                    if proof_id in confirmed_proofs:
                        continue
                    confirmed_proofs.add(proof_id)
                    self._log(
                        now,
                        "rule_confirmation",
                        f"{self.config.rooms[room_id].name}: Bestätigungsgrad 3/3",
                        match.chain,
                        stage_id=settings.stage_id,
                        confirmed=False,
                    )
        self.automatic_states = states
        self.distributed_state = advance_distributed(
            self.config,
            context,
            states,
            sensors,
            self.raw,
            self.quarantine,
            additional,
            now,
            self.distributed_state,
        )
        distributed = self.distributed_state
        if distributed.get("grade"):
            promoted = distributed.get("promoted_at") is not None
            stage = settings.next_stage_id if promoted else settings.stage_id
            if self.stage_allowed(stage):
                chain = [Evidence(**item) for item in distributed["chain"]]
                matches.extend(
                    RuleMatch(
                        DISTRIBUTED_DETECTED_RULE if promoted else DISTRIBUTED_RULE,
                        stage,
                        chain,
                        False,
                        room,
                        expires_at=distributed["next_decay"],
                    )
                    for room in distributed["rooms"]
                )
        return matches

    def _room_rule_matches(self, room_id: str, now: float) -> list[RuleMatch]:
        """Resolve every admitted rule locally without changing its global proof or timers."""
        local = [
            match
            for match in self.rule_matches
            if (
                match.room_id == room_id
                if match.room_id is not None
                else any(room_id in spaces(self.sensors[e.entity_id]) for e in match.chain)
            )
        ]
        resolved = {match.rule_id for match in local}
        sensors = self.rule_sensors
        evidence = list(self.evidence)
        budget = [5000]
        for match in self.rule_matches:
            if match.rule_id in resolved:
                continue
            resolved.add(match.rule_id)
            if match.rule_id in (
                ALARM_RULE,
                AUTO_RULE,
                DETECTED_RULE,
                OUTSIDE_OPENING_RULE,
                DISTRIBUTED_RULE,
                DISTRIBUTED_DETECTED_RULE,
            ):
                continue
            rule = self.config.rules[match.rule_id]
            found = match_with_memory(
                self.config,
                rule,
                sensors,
                self.raw,
                evidence,
                self.quarantine,
                now,
                self.rule_confirmations,
                debouncing=self.debouncing,
                required_room_id=room_id,
                search_budget=budget,
            )
            if found:
                if rule.id in self._person_managed_ids and all(
                    e.role in PERIMETER_ROLES for e in found.chain
                ):
                    continue
                if self._automatic_prerequisite(rule) and not any(
                    any(room in spaces(self.sensors[item.entity_id]) for item in found.chain)
                    and any(item.timestamp >= at for item in found.chain)
                    for room, at in self._detected_contexts(now).items()
                ):
                    continue
                local.append(found)
        return local

    def _recognition_until(self, match, now):
        """Publish the same proof deadline that determines the displayed stage."""
        if match.rule_id in (OUTSIDE_OPENING_RULE, DISTRIBUTED_RULE, DISTRIBUTED_DETECTED_RULE):
            return match.expires_at
        if match.perimeter_report:
            return match.expires_at
        if self.held_alarm and self.held_alarm["rule"] == match.rule_id:
            return None
        if match.rule_id in (AUTO_RULE, DETECTED_RULE):
            state = self.automatic_states.get(match.room_id, {})
            deadline = state.get("next_decay")
            if deadline is not None:
                if match.rule_id == DETECTED_RULE:
                    return deadline
                return (
                    deadline
                    + max(0, state.get("base_grade", state.get("grade", 0)) - 1)
                    * self.config.automatic_detection.quiet_seconds
                )
        rule = self.rule_definition(match.rule_id)
        if not rule:
            return None
        record = self.rule_confirmations.get(rule.id)
        if valid_memory(self.config, rule, record, self.rule_sensors, self.quarantine, now):
            return record["until"]
        if any(c.event == "unavailable" for c in rule.conditions):
            return None
        if (
            len(rule.conditions) == 1
            and rule.conditions[0].count == 1
            and rule.conditions[0].event == "active"
            and not match.confirmed
            and not rule.prerequisite_rule_id
            and any(self.raw.get(e.entity_id) is True for e in match.chain)
        ):
            return None
        deadlines = [
            item.timestamp
            + min(rule.window_seconds, condition.max_age_seconds or rule.window_seconds)
            for item in match.chain
            for condition in rule.conditions
            if accepts(rule, condition, self.sensors[item.entity_id])
        ]
        if rule.prerequisite_rule_id:
            record = self.rule_confirmations.get(rule.prerequisite_rule_id)
            if record:
                deadlines.append(record["until"])
        return min(deadlines) if deadlines else None

    def _room_recognitions(self, matches, now):
        baseline = self.config.stage_rank(self.baseline_stage_id)
        return [
            {
                "stage_id": match.stage_id,
                "level": self.config.stage_rank(match.stage_id),
                "confirmed": match.confirmed,
                "event": self.rule_definition(match.rule_id).conditions[0].event,
                "expires_at": self._recognition_until(match, now),
                "report_id": f"{match.chain[0].entity_id}:{match.chain[0].timestamp}"
                if match.perimeter_report
                else None,
                # The outdoor reports keep their own LVL-2 display deadlines.
                # Only the new contact is the direct trigger held by this proof.
                "sources": [
                    asdict(e)
                    for e in (
                        match.chain[-1:] if match.rule_id == OUTSIDE_OPENING_RULE else match.chain
                    )
                ],
            }
            for match in matches
            if self.config.stage_rank(match.stage_id) > baseline
        ]

    def room_status(self, room_id: str, now: float) -> dict[str, Any]:
        valid = [e for e in self.evidence if self._fresh(e, now)]
        contacts = any(
            e.room_id == room_id and e.role not in PERIMETER_ROLES | INTERIOR_ROLES for e in valid
        )
        motion = any(e.room_id == room_id and e.role in INTERIOR_ROLES for e in valid)
        fault = any(
            s.room_id == room_id and self.raw.get(key) is None and self._included(s)
            for key, s in self.sensors.items()
        )
        flapping = any(
            self.sensors[key].room_id == room_id
            and self._included(self.sensors[key])
            and self.profile
            and 0 <= now - q["since"] < self.profile.correlation_seconds
            for key, q in self.quarantine.items()
            if key in self.sensors
        )
        suspicious = contacts or motion or fault or flapping
        perimeter = any(
            e.role in PERIMETER_ROLES
            and self._perimeter_matches(e, Evidence("", "", "", room_id, now, ""))
            for e in valid
        )
        breach = self.confirmed and any(
            e.room_id == room_id
            or (
                e.role in PERIMETER_ROLES
                and self._perimeter_matches(e, Evidence("", "", "", room_id, now, ""))
            )
            for e in self.breach_chain
        )
        ranks = [self.config.stage_rank(self.baseline_stage_id)]
        for present, rule in (
            (contacts, "single"),
            (motion, "motion"),
            (fault, "fault"),
            (flapping, "flapping"),
            (perimeter, "perimeter"),
        ):
            if present:
                ranks.append(self.config.stage_rank(self.target(rule)))
        if self.config.rules is not None:
            local = self._room_rule_matches(room_id, now)
            breach = any(m.confirmed for m in local)
            ranks = [self.config.stage_rank(self.baseline_stage_id)] + [
                self.config.stage_rank(m.stage_id) for m in local
            ]
            suspicious = any(
                not m.confirmed and any(e.role not in PERIMETER_ROLES for e in m.chain)
                for m in local
            )
            perimeter = any(any(e.role in PERIMETER_ROLES for e in m.chain) for m in local)
        return {
            **(
                {
                    "recognitions": self._room_recognitions(local, now)
                    if self.reactions_enabled
                    else []
                }
                if self.config.rules is not None
                else {}
            ),
            "detection": self._automatic_progress(room_id),
            "level": max(ranks)
            if self.config.rules is not None
            else self.level
            if breach
            else max(ranks),
            "confirmed": breach,
            "suspicion": suspicious,
            "perimeter": perimeter,
            "open": [
                s.entity_id
                for s in self.sensors.values()
                if s.room_id == room_id
                and s.role in CONTACT_ROLES
                and not s.information_only
                and s.entity_id not in self.grouped_inputs
                and self.raw.get(s.entity_id) is True
                and s.entity_id not in self.ignored_windows
            ],
            "motion": [
                s.entity_id
                for s in self.sensors.values()
                if s.room_id == room_id
                and s.role in INTERIOR_ROLES
                and s.entity_id not in self.robot_mask
                and self.raw.get(s.entity_id) is True
            ],
            "persons": [
                s.entity_id
                for s in self.sensors.values()
                if s.role in PERIMETER_ROLES
                and self.raw.get(s.entity_id) is True
                and self._perimeter_matches(
                    Evidence(s.entity_id, "", s.role, s.room_id, now, ""),
                    Evidence("", "", "", room_id, now, ""),
                )
            ],
            "quarantined": [
                s.entity_id
                for s in self.sensors.values()
                if s.room_id == room_id
                and s.entity_id in self.quarantine
                and s.entity_id not in self.ignored_windows
            ],
        }

    def _automatic_progress(self, room_id):
        if not self.reactions_enabled:
            return None
        state = self.automatic_states.get(room_id)
        distributed = self.distributed_state
        if room_id in distributed.get("rooms", []) and distributed.get("grade"):
            if (
                not state
                or (
                    (distributed.get("promoted_at") is not None, distributed["grade"])
                    > (state.get("promoted_at") is not None, state.get("grade", 0))
                )
                or (
                    state.get("grade") == 3
                    and state.get("promoted_at") is None
                    and distributed.get("promoted_at") is None
                    and distributed["full"]["since"] < state["full"]["since"]
                )
            ):
                state = distributed
        if not state or not state.get("grade") or not self.config.automatic_detection:
            return None
        settings = self.config.automatic_detection
        deadline = state["next_decay"]
        if state.get("outdoor_bonus") and state.get("bonus_until") is not None:
            deadline = (
                min(deadline, state["bonus_until"])
                if deadline is not None
                else state["bonus_until"]
            )
        return {
            "rule_id": f"{AUTO_RULE}:{room_id}",
            "name": f"Automatische Erkennung · {self.config.rooms[room_id].name}",
            "room_id": room_id,
            "stage_id": settings.stage_id,
            "detected_at": state.get("promoted_at"),
            "current": state["grade"],
            "target": 3,
            "complete": state["grade"] == 3,
            "remembered": False,
            "next_decay": deadline,
            "until": None,
            "sources": state["chain"],
            "next_level_at": state["full"]["since"] + settings.promote_seconds
            if settings.promotion_enabled
            and state.get("full")
            and state.get("promoted_at") is None
            and deadline is not None
            and deadline >= state["full"]["since"] + settings.promote_seconds
            else None,
        }

    def _rule_progress(self, now: float) -> list[dict]:
        if not self.reactions_enabled:
            return []
        progress = {}
        for match in self.rule_matches:
            if match.rule_id in (AUTO_RULE, DETECTED_RULE):
                continue
            rule = (self.config.rules or {}).get(match.rule_id)
            if rule is None or rule.confirmation_target is None:
                continue
            record = self.rule_confirmations.get(rule.id)
            memory = valid_memory(
                self.config, rule, record, self.rule_sensors, self.quarantine, now
            )
            if memory and any(self.raw.get(e.entity_id) is None for e in memory.chain):
                memory = None
            proof = memory or grade_match(
                self.config,
                rule,
                self.rule_sensors,
                self.raw,
                list(self.evidence),
                self.quarantine,
                now,
                self.debouncing,
            )
            progress[rule.id] = {
                "rule_id": rule.id,
                "name": rule.name,
                "stage_id": rule.stage_id,
                "current": self.rule_grades.get(rule.id, {}).get("grade", 0)
                if rule.confirmation_decay_seconds is not None
                else sum(len(proof.chain) >= threshold for threshold in rule.grade_thresholds)
                if proof
                else 0,
                "target": rule.confirmation_target,
                "complete": self.rule_grades.get(rule.id, {}).get("grade", 0)
                == rule.confirmation_target
                if rule.confirmation_decay_seconds is not None
                else memory is not None,
                "remembered": memory is not None,
                "next_decay": self.rule_grades.get(rule.id, {}).get("next_decay"),
                "until": record["until"] if memory else None,
                "sources": [asdict(e) for e in proof.chain] if proof else [],
            }
        return (
            list(progress.values())
            + self._person_progress()
            + [
                progress
                for room in self.automatic_states
                if (progress := self._automatic_progress(room)) is not None
            ]
        )

    def snapshot(self, now: float) -> dict:
        is_active = bool(self.reactions_enabled and self.profile_id)
        stage_id = self.stage_id if is_active else self.config.stages[0].id
        return {
            "server_time": now,
            "alarm": self.alarm_state.copy() if is_active and self.alarm_state else None,
            "mode": self.mode.value,
            "active": self.reactions_enabled,
            "observing": not self.reactions_enabled,
            "confirmed": self.confirmed if is_active else False,
            "secure": self.secure if is_active else True,
            "evaluation_profile_id": self.evaluation_profile_id,
            "profile_id": self.profile_id,
            "profile_name": (
                self.config.profiles[self.evaluation_profile_id].name
                if self.evaluation_profile_id in self.config.profiles
                else None
            ),
            "coverage": self.coverage_status(),
            "robot_paused_sensors": sorted(self.robot_mask),
            "ignored_windows": sorted(self.ignored_windows),
            "monitored_sensors": [
                sensor.entity_id for sensor in self.sensors.values() if self._included(sensor)
            ],
            "level": self.level if is_active else 0,
            "stage_id": stage_id,
            "stage_name": self.config.stage(stage_id).name,
            "stage_color": self.config.stage(stage_id).color,
            "reactions_enabled": self.reactions_enabled,
            "arming_until": self.arming_until,
            "arming_started_at": self.arming_started_at,
            "pending_until": self.pending_until,
            "quarantine": self.quarantine,
            "raw": self.raw.copy(),
            "last_active": {
                eid: round(t, 2) for eid, t in self.last_active.items() if now - t <= 300
            },
            "last_triggered": {
                eid: round(t, 2) for eid, t in self.last_triggered.items() if now - t <= 300
            },
            "sensor_hold": {
                eid: round(v, 1) for eid, v in self.sensor_hold.items() if eid in self.sensors
            },
            "rooms": {r: self.room_status(r, now) for r in self.config.rooms},
            "events": [e.to_dict() for e in list(self.events)[:50]],
            "breach_chain": [asdict(e) for e in self.breach_chain] if is_active else [],
            "matched_rules": (
                list(dict.fromkeys(m.rule_id for m in self.rule_matches)) if is_active else []
            ),
            "rule_progress": self._rule_progress(now) if is_active else [],
        }

    def persistent_state(self) -> dict:
        """Preserve arming, quarantine, confirmed alarm and log across HA restarts."""
        return {
            "mode": self.mode.value,
            "profile_id": self.profile_id,
            "level": self.level,
            "severity": int(self.severity),
            "stage_id": self.stage_id,
            "latched": self.latched,
            "held_alarm": self.held_alarm,
            "confirmation_rule": self.confirmation_rule,
            "pending_rule": self.pending_rule,
            "last_profile_id": self.last_profile_id,
            "quarantine": self.quarantine,
            "last_active": self.last_active.copy(),
            "last_triggered": self.last_triggered.copy(),
            "sensor_hold": self.sensor_hold.copy(),
            "activity_until": self.activity_until.copy(),
            "change_sources": self.change_sources.copy(),
            "pending_until": self.pending_until,
            "arming_until": self.arming_until,
            "arming_started_at": self.arming_started_at,
            "pending_chain": [asdict(e) for e in self.pending_chain],
            "breach_chain": [asdict(e) for e in self.breach_chain],
            "evidence": [asdict(e) for e in self.evidence],
            "rule_pending": self.rule_pending,
            "rule_confirmations": self.rule_confirmations,
            "rule_grades": self.rule_grades,
            "alarm_state": self.alarm_state,
            "automatic_states": self.automatic_states,
            "distributed_state": self.distributed_state,
            "person_states": self.person_states,
            "outside_opening_state": self.outside_opening_state,
            "action_grade_levels": self._action_grade_levels,
            "robot_suppressed": sorted(self.robot_mask),
            "ignored_windows": self.ignored_windows.copy(),
            "robot_recovering": sorted(
                self.robot_recovering
                | {device["id"] for device in self.robot_devices if device["active"]}
            ),
            "events": [e.to_dict() for e in self.events],
        }

    def restore(self, data: dict, now: float) -> None:
        """Restore evidence only within its original window; never replay actions."""
        self.outside_opening_state = (
            data.get("outside_opening_state", {})
            if isinstance(data.get("outside_opening_state", {}), dict)
            else {}
        )
        self.distributed_state = data.get("distributed_state", {})
        if not isinstance(self.distributed_state, dict):
            self.distributed_state = {}
        saved_person = data.get("person_states", {})
        self.person_states = (
            {
                key: value
                for key, value in saved_person.items()
                if key == "global" and isinstance(value, dict)
            }
            if isinstance(saved_person, dict)
            else {}
        )
        self.profile_id = data.get("profile_id")
        self.alarm_state = (
            restore_alarm(data.get("alarm_state"), self.config.alarm_escalation, now)
            if self.profile_id
            else None
        )
        self.automatic_states = (
            data.get("automatic_states", {})
            if isinstance(data.get("automatic_states", {}), dict)
            else {}
        )
        self.automatic_states = {
            key: value
            for key, value in self.automatic_states.items()
            if key in self.config.rooms and isinstance(value, dict)
        }
        if "profile_id" not in data and data.get("mode", "disarmed").startswith("armed_"):
            self.profile_id = data["mode"]
        if self.profile_id is not None and self.profile_id not in self.config.profiles:
            raise ValueError("Gespeichertes Alarmprofil fehlt; Konfiguration prüfen")
        self.severity = Level(data.get("severity", min(data.get("level", 0), 3)))
        self.stage_id = data.get("stage_id", str(data.get("level", 0)))
        self.config.stage(self.stage_id)
        self.latched = (
            bool(data.get("latched", self.severity == Level.BREACH)) and self.reactions_enabled
        )
        self.held_alarm = data.get("held_alarm") if self.reactions_enabled else None
        self.confirmation_rule = data.get("confirmation_rule")
        self.pending_rule = data.get("pending_rule", "contact_motion")
        self.last_profile_id = data.get("last_profile_id", self.profile_id)
        self.quarantine = {
            k: v
            for k, v in data.get("quarantine", {}).items()
            if k in self.sensors
            and not self.sensors[k].information_only
            and k not in self.grouped_inputs
            and (
                v.get("reason") != "quarantined_flapping"
                or (self.reactions_enabled and self.sensors[k].role in CONTACT_ROLES)
            )
        }
        self.last_active = {
            eid: float(t) for eid, t in data.get("last_active", {}).items() if now - float(t) <= 300
        }
        self.last_triggered = {
            eid: float(t)
            for eid, t in data.get("last_triggered", {}).items()
            if now - float(t) <= 300
        }
        self.sensor_hold = {
            eid: float(v)
            for eid, v in data.get("sensor_hold", {}).items()
            if eid in self.sensors
            and type(v) in (int, float)
            and math.isfinite(float(v))
            and 0.5 <= float(v) <= 120.0
        }
        for key, sensor in self.sensors.items():
            if sensor.activation_mode not in ("change", "press"):
                continue
            deadline = data.get("activity_until", {}).get(key)
            source = data.get("change_sources", {}).get(key)
            current = self.change_sources.get(key)
            if (
                type(deadline) in (int, float)
                and math.isfinite(deadline)
                and 0 < deadline - now <= CHANGE_ACTIVITY_SECONDS
                and type(source) is bool
                and source == current
            ):
                self.activity_until[key] = deadline
                self.raw[key] = True
            else:
                self.last_active.pop(key, None)
        self.arming_until = data.get("arming_until")
        self.arming_started_at = data.get("arming_started_at")
        saved_grades = data.get("action_grade_levels", {})
        self._action_grade_levels = (
            {
                key: value
                for key, value in saved_grades.items()
                if key in {stage.id for stage in self.config.stages}
                and type(value) is int
                and 0 <= value <= 3
            }
            if isinstance(saved_grades, dict)
            else {}
        )
        self.pending_until = data.get("pending_until")
        self.pending_chain = [
            Evidence(
                **(e | {"source_id": self.sensors[e["entity_id"]].source_id or e["entity_id"]})
            )
            for e in data.get("pending_chain", [])
            if e["entity_id"] in self.sensors
            and not self.sensors[e["entity_id"]].information_only
            and e["entity_id"] not in self.grouped_inputs
        ]
        self.breach_chain = [
            Evidence(
                **(e | {"source_id": self.sensors[e["entity_id"]].source_id or e["entity_id"]})
            )
            for e in data.get("breach_chain", [])
            if e["entity_id"] in self.sensors
            and not self.sensors[e["entity_id"]].information_only
            and e["entity_id"] not in self.grouped_inputs
        ]
        self.evidence = deque(
            (
                Evidence(
                    **(e | {"source_id": self.sensors[e["entity_id"]].source_id or e["entity_id"]})
                )
                for e in data.get("evidence", [])
                if e["entity_id"] in self.sensors
                and not self.sensors[e["entity_id"]].information_only
                and e["entity_id"] not in self.grouped_inputs
            ),
            maxlen=2000,
        )
        self.events = deque(
            (EventLog(**e) for e in data.get("events", [])[:MAX_EVENTS]), maxlen=MAX_EVENTS
        )
        allowed = {
            key
            for robot in self.config.robots.values()
            if robot.enabled
            for key, sensor in self.sensors.items()
            if sensor.role in INTERIOR_ROLES
            and sensor.sensor_kind != "light_switch"
            and sensor.room_id in robot.rooms(self.config)
        }
        self.robot_waiting.update(
            key
            for key in data.get("robot_suppressed", [])
            if key in allowed and key not in self.robot_paused and self.raw.get(key) is not False
        )
        self.robot_recovering.update(
            key for key in data.get("robot_recovering", []) if key in self.config.robots
        )
        self.ignored_windows = {
            key: value
            for key, value in data.get("ignored_windows", {}).items()
            if self.reactions_enabled
            and key in self.sensors
            and self.sensors[key].role == Role.ENTRY
            and self.sensors[key].enabled
            and key not in self.grouped_inputs
            and isinstance(value, dict)
            and value.get("source_id") == (self.sensors[key].source_id or key)
            and value.get("room_id") == self.sensors[key].room_id
        }
        self.window_contacts.update(self.ignored_windows)
        self._discard_excluded_evidence()
        if self.config.rules is not None:
            self.rule_confirmations = {
                key: value
                for key, value in data.get("rule_confirmations", {}).items()
                if key in self.config.rules and isinstance(value, dict)
            }
            self.rule_grades = {
                key: value
                for key, value in data.get("rule_grades", {}).items()
                if key in self.config.rules and isinstance(value, dict)
            }
            self._restore_rules(data, now)
            self.tick(now)
            return
        previous_chain = data.get("breach_chain", []) + data.get("pending_chain", [])
        invalid_confirmation = any(
            len(chain) > 1
            and not any(
                self._pair_rule(a, b) for a in chain for b in chain if a.timestamp <= b.timestamp
            )
            for chain in (self.breach_chain, self.pending_chain)
        )
        if invalid_confirmation or any(
            e["entity_id"] not in self.sensors
            or self.sensors[e["entity_id"]].information_only
            or e["entity_id"] in self.grouped_inputs
            for e in previous_chain
        ):
            self.latched = False
            self.held_alarm = None
            self.severity = Level.SECURE
            self.stage_id = self.baseline_stage_id
            self.confirmation_rule = None
            self.pending_until = None
            self.pending_rule = None
            self.pending_chain = []
            self.breach_chain = []
        elif self.latched and self.held_alarm is None:
            self.held_alarm = {
                "stage_id": self.stage_id,
                "rule": self.confirmation_rule or "contact_motion",
                "chain": [asdict(e) for e in self.breach_chain],
            }
        self.tick(now)

    def _restore_rules(self, data: dict, now: float) -> None:
        active = {rule.id: rule for rule in self.active_rules()}

        def proof(chain, stage_id=None):
            if not chain:
                return None
            timestamp = max(e.timestamp for e in chain)
            for rule in active.values():
                if stage_id is not None and rule.stage_id != stage_id:
                    continue
                match = match_with_memory(
                    self.config,
                    rule,
                    self.sensors,
                    {},
                    chain,
                    self.quarantine,
                    timestamp,
                    self.rule_confirmations,
                    proof_only=True,
                )
                if match and match.confirmed:
                    return match
            return None

        previous_held = self.held_alarm
        held = None
        if previous_held:
            try:
                held = proof(
                    [
                        Evidence(**e)
                        for e in previous_held["chain"]
                        if e["entity_id"] in self.sensors
                    ],
                    previous_held["stage_id"],
                )
            except (ValueError, TypeError, KeyError):
                held = None
        self.held_alarm = (
            {
                "rule": held.rule_id,
                "stage_id": held.stage_id,
                "chain": [asdict(e) for e in held.chain],
            }
            if held and self.config.stage(held.stage_id).latch
            else None
        )
        matched = proof(self.breach_chain, self.stage_id) if self.confirmed else None
        if self.confirmed and matched is None:
            self.severity, self.stage_id = Level.SECURE, self.baseline_stage_id
            self.latched, self.breach_chain = False, []
            self.confirmation_rule = None
        elif matched:
            self.confirmation_rule = matched.rule_id
            self.latched = self.latched and self.config.stage(matched.stage_id).latch
            if self.latched:
                self.held_alarm = {
                    "rule": matched.rule_id,
                    "stage_id": matched.stage_id,
                    "chain": [asdict(e) for e in matched.chain],
                }
        for key, value in data.get("rule_pending", {}).items():
            if key not in active or not now < value.get("until", 0) <= now + 600:
                continue
            try:
                chain = [Evidence(**e) for e in value["chain"] if e["entity_id"] in self.sensors]
                candidate = (
                    match_with_memory(
                        self.config,
                        active[key],
                        self.rule_sensors,
                        {}
                        if self.config.stage(active[key].stage_id).requires_confirmation
                        else self.raw,
                        chain,
                        self.quarantine,
                        max(e.timestamp for e in chain)
                        if self.config.stage(active[key].stage_id).requires_confirmation
                        else now,
                        self.rule_confirmations,
                        proof_only=self.config.stage(active[key].stage_id).requires_confirmation,
                    )
                    if chain
                    else None
                )
            except (ValueError, TypeError, KeyError):
                candidate = None
            if candidate:
                self.rule_pending[key] = {
                    "until": value["until"],
                    "chain": [asdict(e) for e in candidate.chain],
                }
        if not self.rule_pending and self.pending_until and self.pending_until > now:
            matched = proof(self.pending_chain)
            if matched:
                self.rule_pending[matched.rule_id] = {
                    "until": self.pending_until,
                    "chain": [asdict(e) for e in matched.chain],
                }
        self.pending_until, self.pending_rule, self.pending_chain = None, None, []
