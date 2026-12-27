"""Clock corrections, PIN limits, recordings, shutdown and collected storage."""

import asyncio
import hashlib
from types import SimpleNamespace as NS

import pytest
from iqalarm_core.clock import AlarmClock
from iqalarm_core.models import Configuration, asdict
from iqalarm_core.sensor_discovery import GATE, classify_entity, normalize_text
from safety_support import HAError, action_module, local_runtime, runtime_module


def test_alarm_clock_continues_at_normal_speed_after_a_backward_jump():
    wall, jumps = [1000.0], []
    clock = AlarmClock(lambda: wall[0], jumps.append)
    assert clock.now() == 1000
    wall[0] = 4600
    assert clock.now() == 4600
    wall[0] = 1001  # The wrong hour is corrected again.
    assert clock.now() == 4600 and jumps == [3599]
    wall[0] = 1006
    assert clock.now() == 4605
    wall[0] = 1005.8  # Jitter is no jump.
    assert clock.now() == pytest.approx(4604.8) and len(jumps) == 1


def test_exit_delay_ends_on_time_after_a_clock_correction(tmp_path, monkeypatch):
    async def scenario():
        wall = [1000.0]
        monkeypatch.setattr(runtime_module, "time", NS(time=lambda: wall[0], monotonic=lambda: 0))
        monkeypatch.setattr(action_module, "time", NS(time=lambda: wall[0]))
        runtime = local_runtime(tmp_path)
        runtime.config.settings.startup_delay_seconds = 30
        await runtime._tick(None)
        wall[0] = 4600
        await runtime._tick(None)
        runtime.dispatcher.outputs["siren.a"] = {
            "kind": "siren",
            "until": 4700,
            "alarm_until": 4700,
        }
        wall[0] = 1001
        await runtime._tick(None)
        assert runtime.dispatcher.outputs["siren.a"]["until"] == 1101
        await runtime.set_profile("armed_night")
        wall[0] = 1020
        await runtime._tick(None)
        assert runtime.engine.arming_until is not None
        wall[0] = 1032
        await runtime._tick(None)
        assert runtime.engine.arming_until is None
        await runtime.hass.drain()
        assert runtime.store.state["clock_offset"] == 3599

    asyncio.run(scenario())


def test_simulation_switch_keeps_configuration_and_collected_evidence(tmp_path):
    async def scenario():
        runtime = local_runtime(tmp_path)
        revision = runtime.config.revision
        runtime.config.settings.simulation_enabled = True
        await runtime.set_simulation(False)
        assert not runtime.simulation_enabled and runtime.config.revision == revision
        assert runtime.store.state["simulation_override"] is False

    asyncio.run(scenario())


def test_wrong_pins_lock_only_the_user_who_guessed(tmp_path):
    async def scenario():
        runtime = local_runtime(tmp_path)
        salt = b"0" * 16
        digest = hashlib.pbkdf2_hmac("sha256", b"2468", salt, 260000).hex()
        runtime.entry.data = {"pin_salt": salt.hex(), "pin_hash": digest}
        for _ in range(8):
            with pytest.raises(HAError, match="erforderlich"):
                await runtime.validate_code(None, "guest")
        await runtime.validate_code("2468", "guest")  # Empty input is no guess.
        for _ in range(5):
            with pytest.raises(HAError, match="Ungültige"):
                await runtime.validate_code("0000", "guest")
        with pytest.raises(HAError, match="Minute"):
            await runtime.validate_code("2468", "guest")
        await runtime.validate_code("2468", "owner")
        guesses = [runtime.validate_code("0000", "bot") for _ in range(20)]
        errors = [str(err) for err in await asyncio.gather(*guesses, return_exceptions=True)]
        assert sum("Ungültige" in err for err in errors) == 5

    asyncio.run(scenario())


def test_recording_may_run_longer_than_other_service_calls(tmp_path):
    async def scenario():
        runtime = local_runtime(tmp_path)
        await runtime.hass.async_add_executor_job(runtime.dispatcher.media_dir.mkdir)
        waits = []
        original = runtime.dispatcher._call

        async def call(*args, wait=30, **kwargs):
            waits.append(wait)
            return await original(*args, wait=wait, **kwargs)

        runtime.dispatcher._call = call
        await runtime.dispatcher._record("camera.garden", 300)
        assert waits == [150]
        metadata = list(runtime.dispatcher.media_dir.glob("*.mp4.json"))
        assert len(metadata) == 1 and "camera.garden" in metadata[0].read_text()

    asyncio.run(scenario())


def test_hanging_device_delays_shutdown_only_briefly_and_after_saving(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime_module, "_DEVICE_SHUTDOWN_WAIT", 0.05)

    async def scenario():
        runtime = local_runtime(tmp_path)
        runtime.dispatcher.outputs["siren.a"] = {
            "kind": "siren",
            "until": 9e12,
            "alarm_until": 9e12,
        }
        saved_first = []

        async def hang(data):
            saved_first.append(len(runtime.store.writes))
            await asyncio.Event().wait()

        runtime.hass.services.hooks["siren", "turn_off"] = hang
        await asyncio.wait_for(runtime.stop(), 1)
        assert saved_first == [1]
        assert runtime.store.outputs["siren.a"]["until"] < 9e12  # Due at the next start.

    asyncio.run(scenario())


def test_disarmed_observation_is_collected_and_armed_changes_are_saved_at_once(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(runtime_module, "_COLLECT_SECONDS", 0.05)

    async def scenario():
        runtime = local_runtime(tmp_path)

        async def motion(active, now):
            runtime.engine.feed("binary_sensor.motion", active, now)
            await runtime.flush()

        for step in range(6):
            await motion(step % 2 == 0, 100 + step)
        assert len(runtime.store.writes) == 0
        await asyncio.sleep(0.06)
        await runtime._tick(None)
        await runtime.hass.drain()
        assert len(runtime.store.writes) == 1
        runtime.engine.feed("binary_sensor.motion", False, runtime.now())
        await runtime.set_profile("armed_night")
        before = len(runtime.store.writes)
        runtime.engine.feed("binary_sensor.contact", True, runtime.now() + 1)
        await runtime.flush()
        assert len(runtime.store.writes) > before

    asyncio.run(scenario())


@pytest.mark.parametrize("name", ["Motor Laufzeit", "Monitor Büro", "Block A", "Clock", "Sektor 3"])
def test_common_word_endings_are_no_locks_or_gates(name):
    assert classify_entity("binary_sensor.x", name, None) != "lock_contact"
    assert not GATE.search(normalize_text(name))


@pytest.mark.parametrize("name", ["Tor", "Hoftor offen", "Einfahrtstor", "Torkontakt"])
def test_gates_are_still_recognized(name):
    assert GATE.search(normalize_text(name))


@pytest.mark.parametrize("name", ["Smart Lock", "Door lock", "front_lock", "Türschloss"])
def test_locks_are_still_recognized(name):
    assert classify_entity("binary_sensor.x", name, None) == "lock_contact"


def test_configuration_with_the_removed_exit_delay_still_loads():
    data = Configuration().to_dict()
    data["profiles"]["armed_night"]["exit_seconds"] = 30
    loaded = Configuration.from_dict(data)
    assert "exit_seconds" not in asdict(loaded.profiles["armed_night"])
