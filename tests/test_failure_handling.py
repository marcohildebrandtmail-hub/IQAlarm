"""Regressions for faults of foreign devices, storage and the external watchdog."""

import asyncio
import importlib.util
import socket
import ssl
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from iqalarm_core.external_monitor import CredentialsRejected, ExternalMonitor
from safety_support import HAError, action_module, local_runtime, runtime_module

SPEC = importlib.util.spec_from_file_location(
    "iqalarm_watchdog_tls", Path(__file__).parents[1] / "external_monitor/server.py"
)
server = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(server)


class Clock:
    """Wall clock for the dispatcher only; asyncio keeps its real one."""

    def __init__(self, monkeypatch):
        self.now = 10_000.0
        fake = NS(time=lambda: self.now, monotonic=time.monotonic)
        monkeypatch.setattr(action_module, "time", fake)


def owned_siren(runtime, until):
    runtime.hass.states.set("siren.a", "on")
    runtime.dispatcher.outputs["siren.a"] = {
        "kind": "siren",
        "until": until,
        "alarm_until": until,
        "data": {"entity_id": "siren.a"},
    }


@pytest.mark.parametrize("error", [HAError("offline"), KeyError("vendor bug"), TimeoutError()])
def test_failed_siren_off_is_retried_within_seconds_not_after_its_duration(
    tmp_path, monkeypatch, error
):
    async def scenario():
        clock = Clock(monkeypatch)
        runtime = local_runtime(tmp_path)
        owned_siren(runtime, clock.now + 3600)
        failures = [error, error]

        async def off(data):
            if failures:
                raise failures.pop()

        runtime.hass.services.hooks["siren", "turn_off"] = off
        await runtime.dispatcher.cleanup(force=True)
        assert runtime.hass.states.get("siren.a").state == "on"
        await runtime.dispatcher.cleanup()
        assert len(runtime.hass.services.calls) == 1  # Not before the short pause.
        clock.now += 2
        await runtime.dispatcher.cleanup()
        assert len(runtime.hass.services.calls) == 2
        clock.now += 5
        await runtime.dispatcher.cleanup()
        assert runtime.hass.states.get("siren.a").state == "off"
        assert not runtime.dispatcher.outputs
        assert len([e for e in runtime.engine.events if e.kind == "action_failed"]) == 1

    asyncio.run(scenario())


def test_new_alarm_reclaims_an_output_that_could_not_be_turned_off(tmp_path, monkeypatch):
    async def scenario():
        clock = Clock(monkeypatch)
        runtime = local_runtime(tmp_path)
        owned_siren(runtime, clock.now + 600)

        async def off(data):
            raise HAError("offline")

        runtime.hass.services.hooks["siren", "turn_off"] = off
        await runtime.dispatcher.cleanup(force=True)
        runtime.dispatcher._claim("siren.a", "siren", clock.now + 180, "alarm", {})
        clock.now += 60
        await runtime.dispatcher.cleanup()
        assert len(runtime.hass.services.calls) == 1
        assert "off_attempts" not in runtime.dispatcher.outputs["siren.a"]

    asyncio.run(scenario())


def test_foreign_exception_neither_stops_other_outputs_nor_disarming(tmp_path):
    async def scenario():
        runtime = local_runtime(tmp_path)
        runtime.engine.set_profile("armed_night", time.time())
        owned_siren(runtime, time.time() + 600)
        runtime.hass.states.set("light.b", "on")
        runtime.dispatcher.outputs["light.b"] = {"kind": "light", "until": time.time() + 600}

        async def off(data):
            raise KeyError("vendor bug")

        runtime.hass.services.hooks["siren", "turn_off"] = off
        await runtime.set_profile(None)
        assert not runtime.engine.reactions_enabled
        assert runtime.hass.states.get("light.b").state == "off"
        assert "siren.a" in runtime.store.outputs  # Persisted for a retry after a restart.
        await runtime.stop()
        assert runtime.stopped

    asyncio.run(scenario())


def test_unexpected_maintenance_fault_does_not_run_ten_times_per_second(tmp_path):
    async def scenario():
        runtime = local_runtime(tmp_path)
        calls = []

        async def broken():
            calls.append(1)
            raise RuntimeError("unexpected")

        runtime.dispatcher.prune_media = broken
        for _ in range(5):
            runtime._next_prune = 0
            await runtime._tick(None)
            await runtime.hass.drain()
        assert len(calls) == 1

    asyncio.run(scenario())


def test_storage_failure_is_reported_and_never_delays_actions(tmp_path, monkeypatch, issues):
    monkeypatch.setattr(runtime_module, "_PERSISTENCE_RETRY_SECONDS", 0.05)
    monkeypatch.setattr(runtime_module, "_PERSISTENCE_FLUSH_WAIT", 5)

    async def scenario():
        runtime = local_runtime(tmp_path)
        original, broken = runtime.store.async_save, [True]

        async def save(**kwargs):
            if broken[0]:
                raise HAError("disk full")
            await original(**kwargs)

        runtime.store.async_save = save
        await runtime._flush_persistence()
        assert issues == [("storage_failed", True)]
        started = time.monotonic()
        await runtime._flush_persistence()
        assert time.monotonic() - started < 0.04
        broken[0] = False
        await runtime.hass.drain()
        assert issues[-1] == ("storage_failed", False)
        assert runtime.store.writes and runtime._persistence_saved == 2

    asyncio.run(scenario())


def monitoring(alarm=None):
    async def persist():
        raise OSError("disk full")  # Must not keep the alarm from being sent.

    runtime = NS(
        hass=None,
        config=NS(external_monitoring={"enabled": True}),
        engine=NS(alarm_state=alarm, reactions_enabled=alarm is not None),
        stopped=True,
        now=time.time,
        persist=persist,
        publish=lambda: None,
    )
    return runtime, ExternalMonitor(runtime)


def test_lost_registration_is_renewed_and_resends_the_running_alarm():
    async def scenario():
        alarm = {"id": "a" * 32, "deadline": time.time() + 60, "duration": 300}
        _, client = monitoring(alarm)
        known, sent = set(), []

        async def request(method, path, body):
            if path == "/v1/systems":
                known.add(body["id"])
                return {"id": body["id"]}
            if path.split("/")[3] not in known:
                raise CredentialsRejected("unknown")
            sent.append((path, body))
            return {"id": path.split("/")[-1]}

        client.request = request
        client.state.update(registered=True, enabled=True, observed=alarm["id"])
        await client.run()
        assert client.state["status"] == "pending" and not client.state["registered"]
        client.reconcile()
        await client.run()
        assert client.state["status"] == "active" and client.state["registered"]
        assert any(b.get("operation") == "start" for _, b in sent)

    asyncio.run(scenario())


def test_monitoring_outage_raises_one_repair_issue_and_withdraws_it(monkeypatch, issues):
    async def scenario():
        _, client = monitoring()
        online = [False]

        async def request(method, path, body):
            if not online[0]:
                raise OSError("down")
            return {"id": body.get("id")}

        client.request = request
        await client.run()
        assert issues == []
        client.failing_since -= 200
        await client.run()
        await client.run()
        assert issues == [("external_monitoring_failed", True)]
        online[0] = True
        await client.run()
        assert issues[-1] == ("external_monitoring_failed", False)

    asyncio.run(scenario())


def test_clock_correction_cannot_block_later_cancellations(monkeypatch):
    async def scenario():
        _, client = monitoring()
        bodies = []

        async def request(method, path, body):
            bodies.append(body)
            return {"id": path.split("/")[-1]}

        client.request = request
        client.state["registered"] = True
        client.state["queue"] = [
            {
                "operation": "start",
                "id": "a" * 32,
                "deadline": time.time() + 4000,
                "duration_seconds": 300,
            }
        ]
        await client.run()
        assert next(b for b in bodies if b.get("operation"))["remaining_seconds"] == 300

    asyncio.run(scenario())


@pytest.fixture
def tls_server(tmp_path):
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    try:
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2"]
            + ["-keyout", key, "-out", cert, "-subj", "/CN=localhost"],
            check=True,
            capture_output=True,
        )
    except FileNotFoundError:
        pytest.skip("openssl is not installed")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    instance = server.MonitorServer(("127.0.0.1", 0), server.Handler, context)
    instance.monitor = server.Monitor(tmp_path / "db.sqlite3")
    threading.Thread(target=instance.serve_forever, daemon=True).start()
    yield instance
    instance.shutdown()
    instance.server_close()


def test_silent_connections_do_not_block_the_watchdog(tls_server):
    address = tls_server.server_address
    silent = [socket.create_connection(address, 3) for _ in range(3)]
    client = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    client.check_hostname, client.verify_mode = False, ssl.CERT_NONE

    def ask():
        with client.wrap_socket(socket.create_connection(address, 3)) as connection:
            connection.sendall(b"GET /v1/x HTTP/1.0\r\n\r\n")
            return connection.recv(20)

    assert b"404" in ask()
    silent += [socket.create_connection(address, 3) for _ in range(5)]
    deadline = time.monotonic() + 3
    while tls_server.connections.total() < 8 and time.monotonic() < deadline:
        time.sleep(0.01)
    with pytest.raises(OSError):  # One address cannot occupy every slot.
        ask()
    for connection in silent:
        connection.close()
    while tls_server.connections and time.monotonic() < deadline:
        time.sleep(0.01)
    assert b"404" in ask()
