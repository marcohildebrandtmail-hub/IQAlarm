"""Shared device identity and push-only entity updates."""

from homeassistant.core import callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import DeviceInfo, Entity

from .const import DOMAIN, NAME, SIGNAL_UPDATE, VERSION


def invalid_request(err: ValueError) -> ServiceValidationError:
    """Show a refused request with its reason instead of an unexpected error."""
    return ServiceValidationError(
        str(err),
        translation_domain=DOMAIN,
        translation_key="request_refused",
        translation_placeholders={"reason": str(err)},
    )


def is_german(runtime) -> bool:
    """Room and window names follow renames live, which translated names cannot do."""
    return runtime.hass.config.language.startswith("de")


class IQAlarmEntity(Entity):
    _attr_should_poll = False
    _attr_has_entity_name = True

    def __init__(self, runtime, key: str) -> None:
        self.runtime = runtime
        self._attr_unique_id = f"{runtime.entry.entry_id}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, runtime.entry.entry_id)},
            name=NAME,
            manufacturer=NAME,
            model="Spatial Correlation Alarm",
            sw_version=VERSION,
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL_UPDATE, self._updated))

    @callback
    def _updated(self) -> None:
        self.async_write_ha_state()
