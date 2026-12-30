"""One music session: frames in, light updates out, restore at the end."""

from __future__ import annotations

import logging
import time
from collections import deque
from collections.abc import Callable
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval

from .colour import Frame, beat_envelope, compute, option
from .const import (
    AUTO_RATE_GENERIC,
    CONF_LIGHT,
    DOMAIN,
    MAX_FRAMES_PER_SECOND,
    OPT_ENABLED,
    OPT_MAX_RATE,
    SESSION_TIMEOUT,
)
from .drivers import Driver, GenericLightDriver

_LOGGER = logging.getLogger(__name__)

SIGNAL_SESSION_CHANGED = f"{DOMAIN}_session_changed"


def _stopped_drivers(hass: HomeAssistant) -> dict[str, Driver]:
    """The last stopped driver of each light, by config entry id. Outlives its session."""
    return hass.data[DOMAIN].setdefault("stopped", {})


@callback
def watch_light(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Notice when an enrolled light is being turned off, so that music starting then won't undo it."""
    stopped = _stopped_drivers(hass)
    if entry.entry_id not in stopped:
        stopped[entry.entry_id] = make_driver(hass, entry)
    stopped[entry.entry_id].listen()


@callback
def release_light(hass: HomeAssistant, entry_id: str) -> None:
    """The reverse of watch_light. The driver is kept, in case the light is only being reloaded."""
    if (driver := _stopped_drivers(hass).get(entry_id)) is not None:
        driver.release()


def make_driver(hass: HomeAssistant, entry: ConfigEntry) -> Driver:
    """Create the driver for an enrolled light."""
    return GenericLightDriver(hass, entry.data[CONF_LIGHT], _rate(entry))


def _rate(entry: ConfigEntry) -> float:
    """The most updates a second this light may get."""
    return option(entry.options, OPT_MAX_RATE) or AUTO_RATE_GENERIC


class Session:
    """Drives every enabled light from one client's frames."""

    def __init__(
        self,
        hass: HomeAssistant,
        session_id: int,
        client_name: str,
        on_end: Callable[[str], None],
    ) -> None:
        self.hass = hass
        self.session_id = session_id
        self.client_name = client_name
        self._on_end = on_end
        self.connection: Any = None
        self.drivers: dict[str, Driver] = {}
        self._last_frame = time.monotonic()
        self._last_beat: float | None = None
        self._recent: deque[float] = deque(maxlen=MAX_FRAMES_PER_SECOND)
        self._ended = False
        self._unsub_watchdog = async_track_time_interval(hass, self._watchdog, timedelta(seconds=1))

    @property
    def active(self) -> bool:
        return not self._ended

    @callback
    def frame(self, frame: Frame) -> None:
        """Handle one frame. Frames over MAX_FRAMES_PER_SECOND are dropped."""
        if self._ended:
            return
        now = time.monotonic()
        if len(self._recent) == self._recent.maxlen and now - self._recent[0] < 1.0:
            return
        self._recent.append(now)
        self._last_frame = now
        if frame.beat:
            self._last_beat = now
        env = beat_envelope(now, self._last_beat)
        wall = time.time()
        for entry in self._reconcile():
            driver = self.drivers[entry.entry_id]
            driver.update(compute(entry.options, frame, wall, env))

    @callback
    def reconcile(self) -> None:
        """Apply a settings change now (e.g. Follow music switched off) instead of at the next frame."""
        if not self._ended:
            self._reconcile()

    @callback
    def _reconcile(self) -> list[ConfigEntry]:
        """Start drivers for newly enabled lights and stop ones that were disabled."""
        wanted = [
            e
            for e in self.hass.config_entries.async_entries(DOMAIN)
            if e.state is ConfigEntryState.LOADED and option(e.options, OPT_ENABLED)
        ]
        ids = {e.entry_id for e in wanted}
        for entry_id in [i for i in self.drivers if i not in ids]:
            self.stop_light(entry_id)
        changed = False
        for entry in wanted:
            driver = self.drivers.get(entry.entry_id)
            if driver is not None and driver.rate != _rate(entry):
                driver.rate = _rate(entry)
                changed = True
            if driver is None:
                driver = make_driver(self.hass, entry)
                _LOGGER.debug(
                    "Session %s: %s via %s at %s/s",
                    self.session_id,
                    driver.entity_id,
                    driver.kind,
                    driver.rate,
                )
                self.drivers[entry.entry_id] = driver
                driver.start(previous=_stopped_drivers(self.hass).pop(entry.entry_id, None))
                changed = True
        if changed:
            async_dispatcher_send(self.hass, SIGNAL_SESSION_CHANGED)
        return wanted

    @callback
    def stop_light(self, entry_id: str) -> None:
        """Restore one light and stop driving it (it rejoins on the next frame if enabled)."""
        driver = self.drivers.pop(entry_id, None)
        if driver is not None:
            driver.stop()
            _stopped_drivers(self.hass)[entry_id] = driver
            async_dispatcher_send(self.hass, SIGNAL_SESSION_CHANGED)

    @callback
    def _watchdog(self, _now) -> None:
        if time.monotonic() - self._last_frame > SESSION_TIMEOUT:
            self.end("timeout")

    @callback
    def end(self, reason: str) -> None:
        """End the session and restore every light."""
        if self._ended:
            return
        self._ended = True
        self._unsub_watchdog()
        _LOGGER.debug("Session %s ended: %s", self.session_id, reason)
        for entry_id in list(self.drivers):
            self.stop_light(entry_id)
        self._on_end(reason)
        async_dispatcher_send(self.hass, SIGNAL_SESSION_CHANGED)
