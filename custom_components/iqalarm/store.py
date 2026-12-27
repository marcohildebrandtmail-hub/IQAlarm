"""Versioned atomic HA storage; configuration changes are committed before use."""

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
        self._migration_backup = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.configuration.before_level_rules", private=True
        )
        self.config = Configuration()
        self.state: dict = {}
        self.outputs: dict = {}

    async def async_load(self) -> None:
        data = await self._store.async_load()
        if data is not None:
            self.config = Configuration.from_dict(data["config"])
            self.state = data.get("state", {})
            self.outputs = data.get("outputs", {})
            if self.config.to_dict() != data["config"]:
                if "rules" not in data["config"]:
                    await self._migration_backup.async_save(data)
                try:
                    await self._write({**data, "config": self.config.to_dict()})
                except HomeAssistantError as err:
                    # A full disk must not keep the alarm system from starting.
                    _LOGGER.error("IQAlarm could not save the migrated configuration: %s", err)

    async def _write(self, data: dict) -> None:
        """Save and prove it: HA's Store only logs a full or read-only disk."""
        write_id = uuid4().hex
        await self._store.async_save({**data, "write_id": write_id})
        if self._hass.state is CoreState.stopping:
            return  # HA defers this write to its final write stage.
        if await self._hass.async_add_executor_job(self._saved_write_id) != write_id:
            raise HomeAssistantError(
                "Speichern fehlgeschlagen. Freien Speicherplatz und Schreibrechte prüfen."
            )

    def _saved_write_id(self) -> str | None:
        try:
            return json.loads(Path(self._store.path).read_bytes())["data"].get("write_id")
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return None

    async def async_save(
        self,
        config: Configuration | None = None,
        state: dict | None = None,
        outputs: dict | None = None,
    ) -> None:
        candidate = {
            "config": (config or self.config).to_dict(),
            "state": self.state if state is None else state,
            "outputs": self.outputs if outputs is None else outputs,
        }
        await self._write(candidate)
        self.config = config or self.config
        self.state = candidate["state"]
        self.outputs = candidate["outputs"]
