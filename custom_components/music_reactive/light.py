"""Per-light "Music colour": a colour wheel for static mode, usable on dashboards.

On means static mode (the light holds this colour; only brightness follows the music); off
returns to the mode used before (scroll or frequency). The colour wheel sets the colour and
turns it on, and the brightness slider sets the maximum brightness while music plays.
Whether the light follows the music at all is the separate Follow music switch.
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_HS_COLOR,
    ColorMode,
    LightEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import color as color_util

from .colour import option
from .const import (
    MODE_SCROLL,
    MODE_STATIC,
    OPT_COLOR,
    OPT_LAST_MODE,
    OPT_MAX_BRIGHTNESS,
    OPT_MIN_BRIGHTNESS,
    OPT_MODE,
)
from .entity import MusicReactiveEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    async_add_entities([MusicColourLight(entry)])


class MusicColourLight(MusicReactiveEntity, LightEntity):
    _attr_icon = "mdi:palette"
    _attr_supported_color_modes = {ColorMode.HS}
    _attr_color_mode = ColorMode.HS

    def __init__(self, entry: ConfigEntry) -> None:
        super().__init__(entry, "colour")

    @property
    def is_on(self) -> bool:
        return option(self._entry.options, OPT_MODE) == MODE_STATIC

    @property
    def hs_color(self) -> tuple[float, float]:
        r, g, b = option(self._entry.options, OPT_COLOR)
        return color_util.color_RGB_to_hs(r, g, b)

    @property
    def brightness(self) -> int:
        return round(option(self._entry.options, OPT_MAX_BRIGHTNESS) * 255 / 100)

    async def async_turn_on(self, **kwargs: Any) -> None:
        new: dict[str, Any] = {OPT_MODE: MODE_STATIC}
        current = option(self._entry.options, OPT_MODE)
        if current != MODE_STATIC:
            new[OPT_LAST_MODE] = current
        if ATTR_HS_COLOR in kwargs:
            hue, sat = kwargs[ATTR_HS_COLOR]
            new[OPT_COLOR] = list(color_util.color_hs_to_RGB(hue, sat))
        if ATTR_BRIGHTNESS in kwargs:
            top = max(1, round(kwargs[ATTR_BRIGHTNESS] * 100 / 255))
            new[OPT_MAX_BRIGHTNESS] = top
            if option(self._entry.options, OPT_MIN_BRIGHTNESS) > top:
                new[OPT_MIN_BRIGHTNESS] = top
        self._set_options(new)

    async def async_turn_off(self, **kwargs: Any) -> None:
        if option(self._entry.options, OPT_MODE) == MODE_STATIC:
            previous = self._entry.options.get(OPT_LAST_MODE, MODE_SCROLL)
            self._set_options({OPT_MODE: previous if previous != MODE_STATIC else MODE_SCROLL})
