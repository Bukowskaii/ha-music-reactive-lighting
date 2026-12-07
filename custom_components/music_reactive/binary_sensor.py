"""Per-light sensor: is a music session driving this light right now."""

from __future__ import annotations

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .entity import MusicReactiveEntity
from .session import SIGNAL_SESSION_CHANGED


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    async_add_entities([ActiveSensor(entry)])


class ActiveSensor(MusicReactiveEntity, BinarySensorEntity):
    _attr_icon = "mdi:waveform"

    def __init__(self, entry: ConfigEntry) -> None:
        super().__init__(entry, "active")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL_SESSION_CHANGED, self._changed))

    @callback
    def _changed(self) -> None:
        self.async_write_ha_state()

    def _driver(self):
        session = self.hass.data.get(DOMAIN, {}).get("session")
        if session is None or not session.active:
            return None
        return session.drivers.get(self._entry.entry_id)

    @property
    def is_on(self) -> bool:
        return self._driver() is not None

    @property
    def extra_state_attributes(self) -> dict:
        driver = self._driver()
        if driver is None:
            return {}
        return {"path": driver.kind, "max_updates_per_second": driver.rate}
