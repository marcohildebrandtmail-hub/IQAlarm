"""Presence simulation hook exposed as a native HA switch."""

from homeassistant.components.switch import SwitchEntity

from .entity import IQAlarmEntity

PARALLEL_UPDATES = 1


async def async_setup_entry(hass, entry, async_add_entities) -> None:
    async_add_entities([IQAlarmSimulationSwitch(entry.runtime_data)])


class IQAlarmSimulationSwitch(IQAlarmEntity, SwitchEntity):
    _attr_translation_key = "simulation"
    _attr_icon = "mdi:home-clock-outline"

    def __init__(self, runtime) -> None:
        super().__init__(runtime, "simulation")

    @property
    def is_on(self) -> bool:
        return self.runtime.simulation_enabled

    async def async_turn_on(self, **kwargs) -> None:
        await self.runtime.set_simulation(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self.runtime.set_simulation(False)
