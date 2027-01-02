"""One music session: frames in, light updates out, restore at the end."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict, deque
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import numpy as np
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval

from .colour import Frame, beat_envelope, compute, option
from .const import (
    AUTO_RATE_GENERIC,
    CALIBRATION_ANSWER,
    CALIBRATION_MIN_BRIGHTNESS,
    CALIBRATION_TIME,
    CONF_LIGHT,
    DEFAULT_GENERAL_OPTIONS,
    DOMAIN,
    GENERAL,
    MAX_DELAY,
    MAX_FRAMES_PER_SECOND,
    OPT_DELAY,
    OPT_ENABLED,
    OPT_KNOWN_SONGS,
    OPT_MAX_RATE,
    OPT_MIN_BRIGHTNESS,
    OPT_SAVE_UNTITLED,
    SESSION_TIMEOUT,
)
from .drivers import Driver, GenericLightDriver
from .songs import BEAT, Follower
from .store import get_store

_LOGGER = logging.getLogger(__name__)

SIGNAL_SESSION_CHANGED = f"{DOMAIN}_session_changed"


def light_entries(hass: HomeAssistant) -> list[ConfigEntry]:
    """The entries of the enrolled lights, so without the general one."""
    return [e for e in hass.config_entries.async_entries(DOMAIN) if e.unique_id != GENERAL]


def general_entry(hass: HomeAssistant) -> ConfigEntry | None:
    """The entry with the settings for all lights."""
    return hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, GENERAL)


def general_option(hass: HomeAssistant, key: str) -> bool:
    """A setting for all lights."""
    entry = general_entry(hass)
    return {**DEFAULT_GENERAL_OPTIONS, **(entry.options if entry else {})}[key]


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


async def shut_down(hass: HomeAssistant) -> None:
    """Home Assistant is going down: wait until the lights are back and the songs are saved."""
    data = hass.data[DOMAIN]
    data["stopping"] = True  # a client that wants to go on has to wait for the restart
    if (session := data.get("session")) is not None:
        session.end("shutdown")
    await asyncio.gather(
        *(driver.settle() for driver in _stopped_drivers(hass).values()),  # also if it ended just before
        get_store(hass).settle(),
        return_exceptions=True,
    )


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
        notify: Callable[[dict[str, Any]], None],
    ) -> None:
        """`notify` sends the client an event."""
        self.hass = hass
        self.session_id = session_id
        self.client_name = client_name
        self._on_end = on_end
        self._notify = notify
        self.known_songs = general_option(hass, OPT_KNOWN_SONGS)  # whether songs are saved and recognised
        self._follower: Follower | None = None  # while they are
        self._playing = ("", "")  # title and artist
        self._early = False
        self.connection: Any = None
        self.drivers: dict[str, Driver] = {}
        self._last_frame = time.monotonic()
        self._last_beat: dict[str, float] = {}  # per light, because each gets the beat at its own time
        self._held: defaultdict[str, set[asyncio.TimerHandle]] = defaultdict(set)
        self._newest: dict[str, float] = {}  # the moment in the music of the last early frame applied
        self._recent: deque[float] = deque(maxlen=MAX_FRAMES_PER_SECOND)
        self._ended = False
        self.calibrating: str | None = None  # the entry id of the light that flashes with the click
        self._asked: tuple[str, asyncio.Future[bool]] | None = None  # the client has yet to answer
        self._calibration_end: asyncio.TimerHandle | None = None
        self._unsub_watchdog = async_track_time_interval(hass, self._watchdog, timedelta(seconds=1))
        if self.known_songs:
            hass.async_create_task(self._listen())

    @property
    def active(self) -> bool:
        return not self._ended

    @callback
    def frame(
        self,
        frame: Frame,
        ahead: float = 0.0,
        click: bool = False,
        sound: np.ndarray | None = None,
        age: float = 0.0,
    ) -> None:
        """Handle one frame, which is `ahead` seconds early.

        `sound` holds the blocks since the last frame, the newest one `age` seconds old. If the song is
        known, a frame from further on in it takes the place of this one.

        An early frame is held until the light's delay before its moment. A live frame is applied at once
        and drops the held ones: the song turned out to be another one.
        Frames over MAX_FRAMES_PER_SECOND are dropped. So are flashes for a `click` after the calibration has
        ended, and music that was still on its way when it began.
        """
        if self._ended:
            return
        now = time.monotonic()
        if len(self._recent) == self._recent.maxlen and now - self._recent[0] < 1.0:
            return
        self._recent.append(now)
        self._last_frame = now
        if click != (self.calibrating is not None):
            return
        if sound is not None and not click and (known := self._recognise(sound, age)) is not None:
            frame, ahead = known
        for entry in self._reconcile():
            if ahead > 0:
                self._hold(entry, frame, ahead)
            else:
                self._drop_held(entry.entry_id)
                self._apply(entry, frame)

    async def _listen(self) -> None:
        """Start recognising songs."""
        store = get_store(self.hass)
        await store.load()
        if not self._ended and self.known_songs and self._follower is None:
            follower = store.follow()
            follower.save_untitled = general_option(self.hass, OPT_SAVE_UNTITLED)
            follower.playing(*self._playing)
            self._follower = follower

    @callback
    def playing(self, title: str, artist: str) -> None:
        """What the client's media player says is on; empty if nothing is."""
        self._playing = (title, artist)
        if self._follower is not None:
            self._follower.playing(title, artist)

    def _recognise(self, sound: np.ndarray, age: float) -> tuple[Frame, float] | None:
        """The frame for a moment further on in the music, and how far ahead that is, if the song is known."""
        known = None
        if (follower := self._follower) is not None:
            follower.feed(sound)
            if (found := follower.ahead(age, MAX_DELAY / 1000)) is not None:
                (bass, whole, colour, beat), ahead = found
                frame = Frame(whole / 255, colour / 255, beat=bool(beat & BEAT), bass=bass / 255)
                known = frame, ahead
        self._tell_early(known is not None)
        return known

    def _tell_early(self, early: bool) -> None:
        if early != self._early:
            self._early = early
            self._notify({"early": early})

    def _apply(self, entry: ConfigEntry, frame: Frame) -> None:
        now = time.monotonic()
        if frame.beat:
            self._last_beat[entry.entry_id] = now
        env = beat_envelope(now, self._last_beat.get(entry.entry_id))
        options = entry.options
        if self.calibrating is not None:
            options = {**options, OPT_MIN_BRIGHTNESS: CALIBRATION_MIN_BRIGHTNESS}
        self.drivers[entry.entry_id].update(compute(options, frame, time.time(), env))

    def _hold(self, entry: ConfigEntry, frame: Frame, ahead: float) -> None:
        """Apply an early frame when it's time for this light."""
        moment = time.monotonic() + ahead
        held = self._held[entry.entry_id]

        @callback
        def due() -> None:
            held.discard(handle)
            # Frames can change places when the delay is changed; an older one is of no use any more.
            if moment > self._newest.get(entry.entry_id, 0.0):
                self._newest[entry.entry_id] = moment
                self._apply(entry, frame)

        wait = max(0.0, ahead - option(entry.options, OPT_DELAY) / 1000)
        handle = self.hass.loop.call_later(wait, due)
        held.add(handle)

    def _drop_held(self, entry_id: str) -> None:
        for handle in self._held.pop(entry_id, ()):
            handle.cancel()
        self._newest.pop(entry_id, None)

    @callback
    def reconcile(self) -> None:
        """Apply a settings change now (e.g. Follow music switched off) instead of at the next frame."""
        if not self._ended:
            self._reconcile()
            if self.calibrating is not None:
                self._keep_calibrating()  # someone is moving the slider

    async def calibrate(self, entry_id: str) -> bool:
        """Flash one light with a click from the client. The other lights are released meanwhile.

        Returns False if the client can't play the click or doesn't hear it. Raises TimeoutError if it
        doesn't answer, as older clients don't.
        """
        if self.calibrating is not None:  # the client is clicking already: only the light changes
            self._start_calibration(entry_id)
            return True
        if self._asked is not None:
            self._asked = (entry_id, self._asked[1])
        else:
            self._asked = (entry_id, self.hass.loop.create_future())
            self._notify({"calibrate": True})
        answer = self._asked[1]
        try:
            async with asyncio.timeout(CALIBRATION_ANSWER):
                return await asyncio.shield(answer)
        except TimeoutError:
            if self._asked is not None and self._asked[1] is answer:
                self._asked = None
                self._notify({"calibrate": False})
            raise

    @callback
    def client_calibrates(self, active: bool) -> None:
        """The client says that it is clicking, or that it can't."""
        if self._asked is not None:
            (entry_id, answer), self._asked = self._asked, None
            if active:
                self._start_calibration(entry_id)
            if not answer.done():
                answer.set_result(active)
        elif not active:
            self.stop_calibration()

    @callback
    def give_up_calibrating(self, entry_id: str) -> None:
        """Stop calibrating this light, or asking the client to."""
        if self.calibrating == entry_id:
            self.stop_calibration()
        elif self._asked is not None and self._asked[0] == entry_id:
            self.client_calibrates(False)
            self._notify({"calibrate": False})

    def _start_calibration(self, entry_id: str) -> None:
        self._drop_held(entry_id)
        if self._follower is not None:
            self._follower.forget()  # the click is in the sound now
        self._tell_early(False)
        self.calibrating = entry_id
        self._keep_calibrating()
        self._reconcile()
        async_dispatcher_send(self.hass, SIGNAL_SESSION_CHANGED)

    def _keep_calibrating(self) -> None:
        if self._calibration_end is not None:
            self._calibration_end.cancel()
        self._calibration_end = self.hass.loop.call_later(CALIBRATION_TIME, self.stop_calibration)

    @callback
    def stop_calibration(self) -> None:
        """Let every light follow the music again."""
        if self.calibrating is None:
            return
        self._drop_held(self.calibrating)
        self.calibrating = None
        self._calibration_end.cancel()
        self._calibration_end = None
        if not self._ended:
            self._notify({"calibrate": False})
            self._reconcile()
        async_dispatcher_send(self.hass, SIGNAL_SESSION_CHANGED)

    @callback
    def _reconcile(self) -> list[ConfigEntry]:
        """Take over changed settings: start drivers for newly enabled lights, stop disabled ones."""
        if self.known_songs != (known := general_option(self.hass, OPT_KNOWN_SONGS)):
            self.known_songs = known
            self._notify({"known_songs": known})
            if known:
                self.hass.async_create_task(self._listen())
            elif self._follower is not None:
                self._follower.forget()
                self._follower = None
                self._tell_early(False)
        if self._follower is not None:
            self._follower.save_untitled = general_option(self.hass, OPT_SAVE_UNTITLED)
        wanted = [
            e for e in light_entries(self.hass) if e.state is ConfigEntryState.LOADED and self._takes_part(e)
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

    def _takes_part(self, entry: ConfigEntry) -> bool:
        if self.calibrating is not None:
            return entry.entry_id == self.calibrating
        return option(entry.options, OPT_ENABLED)

    @callback
    def stop_light(self, entry_id: str) -> None:
        """Restore one light and stop driving it (it rejoins on the next frame if enabled)."""
        self._drop_held(entry_id)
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
        if self._follower is not None:
            self._follower.stop_recording()
            self._follower = None
            get_store(self.hass).write_used()
        self.stop_calibration()
        if self._asked is not None:
            self.client_calibrates(False)
        _LOGGER.debug("Session %s ended: %s", self.session_id, reason)
        for entry_id in list(self.drivers):
            self.stop_light(entry_id)
        self._on_end(reason)
        async_dispatcher_send(self.hass, SIGNAL_SESSION_CHANGED)
