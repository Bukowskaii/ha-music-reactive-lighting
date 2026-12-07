"""Per-light colour mode select."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .colour import option
from .const import MODE_STATIC, MODES, OPT_LAST_MODE, OPT_MODE, OPT_SOURCE, SOURCES
from .entity import MusicReactiveEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    async_add_entities([ModeSelect(entry), SourceSelect(entry)])


class ModeSelect(MusicReactiveEntity, SelectEntity):
    _attr_options = MODES

    def __init__(self, entry: ConfigEntry) -> None:
        super().__init__(entry, "mode")

    @property
    def current_option(self) -> str:
        return option(self._entry.options, OPT_MODE)

    async def async_select_option(self, option_value: str) -> None:
        values = {OPT_MODE: option_value}
        if option_value == MODE_STATIC and self.current_option != MODE_STATIC:
            values[OPT_LAST_MODE] = self.current_option  # where the Music colour control returns to
        self._set_options(values)


class SourceSelect(MusicReactiveEntity, SelectEntity):
    _attr_options = SOURCES
    _attr_icon = "mdi:speaker"

    def __init__(self, entry: ConfigEntry) -> None:
        super().__init__(entry, "source")

    @property
    def current_option(self) -> str:
        return option(self._entry.options, OPT_SOURCE)

    async def async_select_option(self, option_value: str) -> None:
        self._set_option(OPT_SOURCE, option_value)
