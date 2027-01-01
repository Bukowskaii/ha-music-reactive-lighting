"""Per-light delay: how much earlier than the music the light needs its commands."""

from __future__ import annotations

from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .colour import option
from .const import DELAY_STEP, MAX_DELAY, OPT_DELAY
from .entity import MusicReactiveEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    async_add_entities([DelayNumber(entry)])


class DelayNumber(MusicReactiveEntity, NumberEntity):
    _attr_device_class = NumberDeviceClass.DURATION
    _attr_icon = "mdi:timer-music-outline"
    _attr_mode = NumberMode.SLIDER
    _attr_native_min_value = 0
    _attr_native_max_value = MAX_DELAY
    _attr_native_step = DELAY_STEP
    _attr_native_unit_of_measurement = UnitOfTime.MILLISECONDS

    def __init__(self, entry: ConfigEntry) -> None:
        super().__init__(entry, "delay")

    @property
    def native_value(self) -> int:
        return option(self._entry.options, OPT_DELAY)

    async def async_set_native_value(self, value: float) -> None:
        self._set_option(OPT_DELAY, int(value))
