"""Versioned atomic HA storage; configuration changes are committed before use.

Configuration and running state live in separate files. The state changes with
every relevant sensor event, the much larger configuration only on a save.
"""

import json
import logging
from pathlib import Path
from uuid import uuid4

from homeassistant.core import CoreState, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store

from .const import DOMAIN, STORAGE_VERSION
from .models import Configuration

_LOGGER = logging.getLogger(__name__)


class IQAlarmStore:
    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass
        self._store = Store(hass, STORAGE_VERSION, f"{DOMAIN}.configuration", private=True)
        self._state_store = Store(hass, STORAGE_VERSION, f"{DOMAIN}.state", private=True)
        self._migration_backup = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.configuration.before_level_rules", private=True
        )
        self._saved_config: dict | None = None
        self.config = Configuration()
        self.state: dict = {}
        self.outputs: dict = {}

    async def async_load(self) -> None:
        data = await self._store.async_load()
        if data is None:
            return
        self.config = Configuration.from_dict(data["config"])
        # Up to 2.21 the state was part of the configuration file. If it is there,
        # it is also the newest one, for example after a temporary downgrade.
        running = None if "state" in data else await self._state_store.async_load()
        migrate = running is None
        if migrate:
            running = data
        self.state = running.get("state", {})
        self.outputs = running.get("outputs", {})
        config = self.config.to_dict()
        if not migrate and config == data["config"]:
            self._saved_config = config
            return
        try:
            if "rules" not in data["config"]:
                await self._migration_backup.async_save(data)
            await self.async_save()
        except HomeAssistantError as err:
            # A full disk must not keep the alarm system from starting.
            _LOGGER.error("IQAlarm could not save the migrated data: %s", err)

    async def _write(self, store: Store, data: dict) -> None:
        """Save and prove it: HA's Store only logs a full or read-only disk."""
        write_id = uuid4().hex
        await store.async_save({**data, "write_id": write_id})
        if self._hass.state is CoreState.stopping:
            return  # HA defers this write to its final write stage.
        if await self._hass.async_add_executor_job(_saved_write_id, store.path) != write_id:
            raise HomeAssistantError(
                "Speichern fehlgeschlagen. Freien Speicherplatz und Schreibrechte prüfen."
            )

    async def async_save(
        self,
        config: Configuration | None = None,
        state: dict | None = None,
        outputs: dict | None = None,
    ) -> None:
        running = {
            "state": self.state if state is None else state,
            "outputs": self.outputs if outputs is None else outputs,
        }
        candidate = (config or self.config).to_dict()
        # State first: only with a safely stored state may the configuration
        # file drop the copy that older versions kept in it.
        await self._write(self._state_store, running)
        if candidate != self._saved_config:
            self._saved_config = None
            await self._write(self._store, {"config": candidate})
            self._saved_config = candidate
        self.config = config or self.config
        self.state = running["state"]
        self.outputs = running["outputs"]

    async def async_remove(self) -> None:
        for store in (self._store, self._state_store, self._migration_backup):
            await store.async_remove()


def _saved_write_id(path: str) -> str | None:
    try:
        return json.loads(Path(path).read_bytes())["data"].get("write_id")
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
