"""Music Reactive Lighting: lights that follow music analysed on a desktop client."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from . import websocket
from .const import DOMAIN
from .session import release_light, watch_light

PLATFORMS = [Platform.BINARY_SENSOR, Platform.LIGHT, Platform.SELECT, Platform.SWITCH]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    hass.data.setdefault(DOMAIN, {"session": None})
    websocket.async_register(hass)

    async def _on_stop(_event: Event) -> None:
        # put the lights back before HA goes down
        if (session := hass.data[DOMAIN].get("session")) is not None:
            drivers = list(session.drivers.values())
            session.end("shutdown")
            for driver in drivers:
                await driver.stop()

    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _on_stop)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    watch_light(hass, entry)
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    return True


async def _async_options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    if (session := hass.data.get(DOMAIN, {}).get("session")) is not None:
        session.reconcile()


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    session = hass.data.get(DOMAIN, {}).get("session")
    if session is not None:
        session.stop_light(entry.entry_id)
    release_light(hass, entry.entry_id)
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
