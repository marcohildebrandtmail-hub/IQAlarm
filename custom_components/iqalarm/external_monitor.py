"""Durable, authenticated remote monitoring with no networking while disabled."""

import asyncio
import logging
import secrets
import time
from types import SimpleNamespace
from uuid import uuid4

from .issues import set_issue

_LOGGER = logging.getLogger(__name__)
_COMMIT_WAIT = 2
_ISSUE_AFTER_SECONDS = 180


class CredentialsRejected(OSError):
    """The service no longer knows this system, for example after losing its database."""


class ExternalMonitor:
    def __init__(self, runtime):
        self.runtime = runtime
        self.state = {
            "id": uuid4().hex,
            "secret": secrets.token_urlsafe(32),
            "registered": False,
            "enabled": False,
            "queue": [],
            "observed": None,
            "status": "disabled",
        }
        self.task = None
        self.next_attempt = 0
        self.desired_enabled = None
        self.desired_label = None
        self.desired_phones = None
        self.failing_since = None
        self.issue_active = False

    def restore(self, state):
        if isinstance(state, dict) and len(state.get("id", "")) == 32 and state.get("secret"):
            self.state = {**self.state, **state}

    def public(self):
        return {
            "id": self.state["id"],
            "enabled": self.runtime.config.external_monitoring.get("enabled", False),
            "status": self.state["status"],
            "pending": len(self.state["queue"]),
        }

    def reconcile(self):
        enabled = self.runtime.config.external_monitoring.get("enabled", False)
        user_label = self.runtime.config.external_monitoring.get("user_label", "deinem Freund")
        phones = self.runtime.config.external_monitoring.get("phone_numbers")
        alarm = self.runtime.engine.alarm_state if self.runtime.engine.reactions_enabled else None
        old = self.state.get("observed")
        changed = (
            enabled != self.desired_enabled
            or user_label != self.desired_label
            or phones != self.desired_phones
        )
        self.desired_enabled = enabled
        self.desired_label = user_label
        self.desired_phones = list(phones) if phones is not None else None
        # An alarm already registered externally must be cancelled explicitly;
        # disconnection, disabled monitoring or an HA shutdown never cancels it.
        if old and (alarm is None or old != alarm["id"]):
            self.state["queue"] = [
                item
                for item in self.state["queue"]
                if not (item["id"] == old and item["operation"] == "start")
            ]
            self.state["queue"].append({"operation": "cancel", "id": old})
            self.state["observed"] = None
            changed = True
        if enabled and alarm and self.state["observed"] is None:
            item = {"operation": "start", "id": alarm["id"], "deadline": alarm["deadline"]}
            if alarm.get("duration") is not None:
                item["duration_seconds"] = alarm["duration"]
            self.state["queue"].append(item)
            self.state["observed"] = alarm["id"]
            changed = True
        if changed:
            self.next_attempt = 0
        wanted = enabled or bool(self.state["queue"]) or self.state["enabled"]
        if not wanted:
            self.state["status"] = "disabled"
            self._clear_failure()
            return
        if (
            not self.runtime.stopped
            and time.time() >= self.next_attempt
            and (self.task is None or self.task.done())
        ):
            self.task = self.runtime.hass.async_create_background_task(
                self.run(), "IQAlarm external monitoring"
            )

    async def request(self, method, path, body):
        import aiohttp
        from homeassistant.helpers.aiohttp_client import async_get_clientsession

        config = self.runtime.config.external_monitoring
        if not config.get("url"):
            raise ValueError("Dienstadresse fehlt")
        ssl = (
            aiohttp.Fingerprint(bytes.fromhex(config["certificate_sha256"]))
            if config.get("certificate_sha256")
            else True
        )
        session = async_get_clientsession(self.runtime.hass)
        async with session.request(
            method,
            config["url"].rstrip("/") + path,
            json=body,
            headers={"Authorization": "Bearer " + self.state["secret"]},
            ssl=ssl,
            timeout=aiohttp.ClientTimeout(total=5),
            allow_redirects=False,
        ) as response:
            result = await response.json()
            if response.status == 409 and path == "/v1/systems":
                return None
            if response.status == 401 and path != "/v1/systems":
                raise CredentialsRejected("Überwachungsdienst kennt diese Anlage nicht mehr")
            if response.status not in (200, 201):
                raise OSError("Überwachungsdienst hat die Meldung nicht bestätigt")
            return result

    async def _commit(self):
        """Save first where possible; a broken disk must not suppress the alarm message."""
        try:
            async with asyncio.timeout(_COMMIT_WAIT):
                await self.runtime.persist()
        except Exception as err:
            _LOGGER.warning("IQAlarm monitoring state not saved yet: %s", type(err).__name__)

    def _register_again(self):
        self.state["registered"] = False
        observed = self.state["observed"]
        engine = self.runtime.engine
        alarm = engine.alarm_state if engine.reactions_enabled else None
        if (
            alarm
            and alarm["id"] == observed
            and not any(item["id"] == observed for item in self.state["queue"])
        ):
            # The service lost the running alarm together with the registration.
            self.state["observed"] = None

    def _failed(self, err):
        now = time.monotonic()
        if self.failing_since is None:
            self.failing_since = now
            _LOGGER.warning("IQAlarm external monitoring is not reachable: %s", type(err).__name__)
        changed = self.state["status"] != "pending"
        self.state["status"] = "pending"
        self.next_attempt = time.time() + 5
        if not self.issue_active and now - self.failing_since >= _ISSUE_AFTER_SECONDS:
            self.issue_active = True
            set_issue(self.runtime.hass, "external_monitoring_failed", True)
        if changed:
            self.runtime.publish()

    def _recovered(self):
        if self.failing_since is not None:
            _LOGGER.info("IQAlarm external monitoring is connected again")
        self._clear_failure()
        self.runtime.publish()

    def _clear_failure(self):
        self.failing_since = None
        if self.issue_active:
            self.issue_active = False
            set_issue(self.runtime.hass, "external_monitoring_failed", False)

    async def run(self):
        try:
            # Commit identity and outbox before transmitting anything.
            await self._commit()
            if not self.state["registered"]:
                for _ in range(8):
                    result = await self.request(
                        "POST",
                        "/v1/systems",
                        {"id": self.state["id"], "secret": self.state["secret"]},
                    )
                    if result is not None:
                        self.state["registered"] = True
                        break
                    self.state["id"] = uuid4().hex
                    self.state["secret"] = secrets.token_urlsafe(32)
                    await self._commit()
                else:
                    raise OSError("Keine freie System-ID erhalten")
            base = "/v1/systems/" + self.state["id"]
            enabled = self.runtime.config.external_monitoring.get("enabled", False)
            user_label = self.runtime.config.external_monitoring.get("user_label", "deinem Freund")
            metadata = {"user_label": user_label}
            if "phone_numbers" in self.runtime.config.external_monitoring:
                metadata["phone_numbers"] = self.runtime.config.external_monitoring["phone_numbers"]
            # Start messages must be delivered before a later disabling update.
            if enabled or any(item["operation"] == "start" for item in self.state["queue"]):
                await self.request("PUT", base + "/enabled", {"enabled": True, **metadata})
                self.state["enabled"] = True
            while self.state["queue"]:
                item = self.state["queue"][0]
                body = {"operation": item["operation"]}
                if item["operation"] == "start":
                    # A corrected clock may exceed the original duration. The service
                    # rejects that, which would block every later cancellation.
                    body["remaining_seconds"] = min(
                        max(0, item["deadline"] - self.runtime.now()),
                        item.get("duration_seconds", 86400),
                    )
                    if "duration_seconds" in item:
                        body["duration_seconds"] = item["duration_seconds"]
                result = await self.request("POST", base + "/alarms/" + item["id"], body)
                if result.get("id") != item["id"]:
                    raise OSError("Alarm-ID wurde nicht bestätigt")
                if item in self.state["queue"]:
                    self.state["queue"].remove(item)
                await self._commit()
            if not enabled and self.state["enabled"]:
                await self.request("PUT", base + "/enabled", {"enabled": False, **metadata})
                self.state["enabled"] = False
            self.state["status"] = "active" if enabled else "disabled"
            self.next_attempt = (
                time.time() + 30
                if (
                    enabled == self.runtime.config.external_monitoring.get("enabled", False)
                    and user_label
                    == self.runtime.config.external_monitoring.get("user_label", "deinem Freund")
                    and metadata.get("phone_numbers")
                    == self.runtime.config.external_monitoring.get("phone_numbers")
                )
                else 0
            )
            self._recovered()
            await self._commit()
        except asyncio.CancelledError:
            raise
        except CredentialsRejected as err:
            self._register_again()
            self._failed(err)
        except Exception as err:
            # Keep credentials and unacknowledged events private and durable.
            self._failed(err)
        finally:
            if (
                self.runtime.config.external_monitoring.get("enabled", False)
                != self.desired_enabled
                or self.state["queue"]
            ):
                self.next_attempt = min(self.next_attempt, time.time() + 5)
            self.runtime.publish()


async def sign_off(hass, config, state) -> None:
    """Deliver open cancellations and disable monitoring when IQAlarm is removed."""
    if not isinstance(state, dict) or not state.get("registered"):
        return

    async def nothing():
        """The stored data is deleted right after this."""

    monitor = ExternalMonitor(
        SimpleNamespace(
            hass=hass,
            config=SimpleNamespace(
                external_monitoring={**config.external_monitoring, "enabled": False}
            ),
            engine=SimpleNamespace(alarm_state=None, reactions_enabled=False),
            stopped=True,
            now=time.time,
            persist=nothing,
            publish=lambda: None,
        )
    )
    monitor.restore(state)
    monitor.reconcile()
    if monitor.state["queue"] or monitor.state["enabled"]:
        async with asyncio.timeout(10):
            await monitor.run()
