"""Config flow: one entry per enrolled light; options are its music settings."""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import selector

from .const import (
    CONF_LIGHT,
    DEFAULT_OPTIONS,
    DOMAIN,
    MAX_RATE_LIMIT,
    MODES,
    OPT_BEAT_BOOST,
    OPT_COLOR,
    OPT_CYCLE,
    OPT_ENABLED,
    OPT_MAX_BRIGHTNESS,
    OPT_MAX_RATE,
    OPT_MIN_BRIGHTNESS,
    OPT_MODE,
    OPT_MUSIC_MODE,
    OPT_SATURATION,
    OPT_SOURCE,
    SOURCES,
)


def _percent() -> selector.NumberSelector:
    return selector.NumberSelector(
        selector.NumberSelectorConfig(min=0, max=100, step=1, unit_of_measurement="%", mode="slider")
    )


def options_schema(current: dict[str, Any]) -> vol.Schema:
    o = {**DEFAULT_OPTIONS, **current}
    return vol.Schema(
        {
            vol.Required(OPT_MODE, default=o[OPT_MODE]): selector.SelectSelector(
                selector.SelectSelectorConfig(options=MODES, translation_key="mode")
            ),
            vol.Required(OPT_SOURCE, default=o[OPT_SOURCE]): selector.SelectSelector(
                selector.SelectSelectorConfig(options=SOURCES, translation_key="source")
            ),
            vol.Required(OPT_COLOR, default=list(o[OPT_COLOR])): selector.ColorRGBSelector(),
            vol.Required(OPT_CYCLE, default=o[OPT_CYCLE]): selector.NumberSelector(
                selector.NumberSelectorConfig(min=5, max=600, step=5, unit_of_measurement="s", mode="box")
            ),
            vol.Required(OPT_MIN_BRIGHTNESS, default=o[OPT_MIN_BRIGHTNESS]): _percent(),
            vol.Required(OPT_MAX_BRIGHTNESS, default=o[OPT_MAX_BRIGHTNESS]): _percent(),
            vol.Required(OPT_SATURATION, default=o[OPT_SATURATION]): _percent(),
            vol.Required(OPT_BEAT_BOOST, default=o[OPT_BEAT_BOOST]): _percent(),
            vol.Required(OPT_MAX_RATE, default=o[OPT_MAX_RATE]): selector.NumberSelector(
                selector.NumberSelectorConfig(min=0, max=MAX_RATE_LIMIT, step=1, mode="box")
            ),
            vol.Required(OPT_MUSIC_MODE, default=o[OPT_MUSIC_MODE]): bool,
            vol.Required(OPT_ENABLED, default=o[OPT_ENABLED]): bool,
        }
    )


class MusicReactiveConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            entity_id = user_input[CONF_LIGHT]
            if entity_id in self._own_lights():
                return self.async_abort(reason="own_light")
            await self.async_set_unique_id(entity_id)
            self._abort_if_unique_id_configured()
            state = self.hass.states.get(entity_id)
            title = state.name if state else entity_id
            return self.async_create_entry(
                title=title,
                data={CONF_LIGHT: entity_id},
                options=dict(DEFAULT_OPTIONS),
            )
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_LIGHT): selector.EntitySelector(
                        selector.EntitySelectorConfig(domain="light", exclude_entities=self._own_lights())
                    )
                }
            ),
        )

    def _own_lights(self) -> list[str]:
        """Our own Music colour lights must not be enrolled (they would drive themselves)."""
        registry = er.async_get(self.hass)
        return [
            e.entity_id for e in registry.entities.values() if e.platform == DOMAIN and e.domain == "light"
        ]

    @staticmethod
    @callback
    def async_get_options_flow(config_entry) -> OptionsFlow:
        return MusicReactiveOptionsFlow()


class MusicReactiveOptionsFlow(OptionsFlow):
    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            if user_input[OPT_MAX_BRIGHTNESS] < user_input[OPT_MIN_BRIGHTNESS]:
                return self.async_show_form(
                    step_id="init",
                    data_schema=options_schema(user_input),
                    errors={OPT_MAX_BRIGHTNESS: "max_below_min"},
                )
            for key in (
                OPT_CYCLE,
                OPT_MIN_BRIGHTNESS,
                OPT_MAX_BRIGHTNESS,
                OPT_SATURATION,
                OPT_BEAT_BOOST,
                OPT_MAX_RATE,
            ):
                user_input[key] = int(user_input[key])
            user_input[OPT_COLOR] = [int(c) for c in user_input[OPT_COLOR]]
            return self.async_create_entry(data=user_input)
        return self.async_show_form(
            step_id="init", data_schema=options_schema(dict(self.config_entry.options))
        )
