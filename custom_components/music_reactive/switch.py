"""Switches: whether a light takes part in the music, and whether it flashes with a click to tune its delay.

The general entry has two for all lights: whether known songs are sent early, and which are saved."""

from __future__ import annotations

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .colour import option
from .const import CONF_LIGHT, DOMAIN, GENERAL, OPT_ENABLED, OPT_KNOWN_SONGS, OPT_SAVE_UNTITLED
from .entity import MusicReactiveEntity
from .session import SIGNAL_SESSION_CHANGED, Session, general_option


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    if entry.unique_id == GENERAL:
        async_add_entities(
            [
                GeneralSwitch(entry, OPT_KNOWN_SONGS, "mdi:playlist-music"),
                GeneralSwitch(entry, OPT_SAVE_UNTITLED, "mdi:playlist-plus"),
            ]
        )
    else:
        async_add_entities([EnabledSwitch(entry), CalibrateSwitch(entry)])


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


class CalibrateSwitch(MusicReactiveEntity, SwitchEntity):
    """On while the light flashes with a click from the client. It turns itself off after a while."""

    _attr_icon = "mdi:metronome"

    def __init__(self, entry: ConfigEntry) -> None:
        super().__init__(entry, "calibrate")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(self.hass, SIGNAL_SESSION_CHANGED, self.async_write_ha_state)
        )

    def _session(self) -> Session | None:
        return self.hass.data[DOMAIN].get("session")

    @property
    def is_on(self) -> bool:
        session = self._session()
        return session is not None and session.calibrating == self._entry.entry_id

    async def async_turn_on(self, **kwargs) -> None:
        session = self._session()
        if session is None:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_client")
        light = self.hass.states.get(self._entry.data[CONF_LIGHT])
        if light is None or light.state != STATE_ON:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="light_not_on")
        try:
            started = await session.calibrate(self._entry.entry_id)
        except TimeoutError as e:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="no_answer") from e
        if not started:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="no_click")

    async def async_turn_off(self, **kwargs) -> None:
        if (session := self._session()) is not None:
            session.give_up_calibrating(self._entry.entry_id)


class GeneralSwitch(MusicReactiveEntity, SwitchEntity):
    """A setting for all lights."""

    def __init__(self, entry: ConfigEntry, key: str, icon: str) -> None:
        super().__init__(entry, key)
        self._key = key
        self._attr_icon = icon

    @property
    def is_on(self) -> bool:
        return general_option(self.hass, self._key)

    async def async_turn_on(self, **kwargs) -> None:
        self._set_option(self._key, True)

    async def async_turn_off(self, **kwargs) -> None:
        self._set_option(self._key, False)
