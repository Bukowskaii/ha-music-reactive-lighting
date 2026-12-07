"""Per-light switch: take part in music sessions or not."""

from __future__ import annotations

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .colour import option
from .const import OPT_ENABLED
from .entity import MusicReactiveEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    async_add_entities([EnabledSwitch(entry)])


class EnabledSwitch(MusicReactiveEntity, SwitchEntity):
    _attr_icon = "mdi:music-note"

    def __init__(self, entry: ConfigEntry) -> None:
        super().__init__(entry, "enabled")

    @property
    def is_on(self) -> bool:
        return bool(option(self._entry.options, OPT_ENABLED))

    async def async_turn_on(self, **kwargs) -> None:
        self._set_option(OPT_ENABLED, True)

    async def async_turn_off(self, **kwargs) -> None:
        self._set_option(OPT_ENABLED, False)
