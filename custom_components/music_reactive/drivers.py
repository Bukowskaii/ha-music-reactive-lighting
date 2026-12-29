"""Drivers: how a colour reaches one light, and how the light is put back afterwards."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import time
from dataclasses import replace
from typing import Any

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_COLOR_MODE,
    ATTR_EFFECT,
    ATTR_EFFECT_LIST,
    ATTR_HS_COLOR,
    ATTR_SUPPORTED_COLOR_MODES,
    EFFECT_OFF,
    ColorMode,
)
from homeassistant.components.light import DOMAIN as LIGHT_DOMAIN
from homeassistant.const import ATTR_ENTITY_ID, SERVICE_TURN_ON, STATE_ON, STATE_UNAVAILABLE
from homeassistant.core import CALLBACK_TYPE, Event, EventStateChangedData, HomeAssistant, State, callback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.state import async_reproduce_state

from .colour import Colour

_LOGGER = logging.getLogger(__name__)

# Longest wait for an in-flight command before restoring anyway.
STOP_GRACE = 10.0
# Pacing: a light that struggles gets more time, so commands never pile up on it or its network.
# A command that takes this long (or fails) means it is struggling; most take 0.02 to 0.2 s.
SLOW_COMMAND = 0.5
# Then the time between updates grows by this factor, up to MAX_INTERVAL seconds...
BACKOFF = 2.0
MAX_INTERVAL = 4.0
# ...and shrinks by this factor with every command that goes through quickly.
RECOVERY = 0.9
# Up to this many seconds between updates (about 3 a second) single beats can be shown.
BEAT_GAP = 0.35
# How often to check whether an offline light is back before capturing its state.
OFFLINE_POLL = 1.0
# How long after a restore HA may still show the music colours. Lights behind a hub report
# late: up to 7 s was measured on Matter lights.
RESTORE_SETTLE = 15.0
# After a restore, check this often that it took effect, for up to RESTORE_VERIFY seconds.
RESTORE_CHECK = 3.0
RESTORE_VERIFY = 60.0
RESTORE_RETRIES = 3
# How far a restored colour may be from the captured one, in % of the colour wheel's radius.
# Lights round and gamut-limit colours, so this is generous (about 9 degrees of hue).
COLOUR_TOLERANCE = 15.0
# While the light still reports an effect during the music, end it again after this long, this often.
EFFECT_RETRY = 3.0
EFFECT_TRIES = 3

_COLOUR_MODES = {
    ColorMode.HS,
    ColorMode.XY,
    ColorMode.RGB,
    ColorMode.RGBW,
    ColorMode.RGBWW,
}


def _active_effect(state: State | None) -> str | None:
    """The effect a light is running, or None."""
    effect = state.attributes.get(ATTR_EFFECT) if state else None
    return None if effect == EFFECT_OFF else effect


def _same_colour(now: tuple[float, float] | None, before: tuple[float, float] | None) -> bool:
    """Whether two hs colours are close on the colour wheel (hue means little near white)."""
    if now is None or before is None:
        return before is None
    a, b = ((s * math.cos(math.radians(h)), s * math.sin(math.radians(h))) for h, s in (now, before))
    return math.dist(a, b) <= COLOUR_TOLERANCE


class Driver:
    """Sends colours at most `rate` times a second, and less often to a light that struggles."""

    kind = "base"

    def __init__(self, hass: HomeAssistant, entity_id: str, rate: float) -> None:
        self.hass = hass
        self.entity_id = entity_id
        self.rate = rate
        self._latest: Colour | None = None
        self._levels: list[float] = []  # brightness of every colour since the last update
        self._interval = 1.0 / rate  # current time between updates
        self._easier = 1.0  # grows each time the light drops out
        self._dropped_out = False
        self._unsub_state: CALLBACK_TYPE | None = None
        self._wake = asyncio.Event()
        self._sender: asyncio.Task | None = None
        self._started: asyncio.Task | None = None
        self._stopped = False
        self._captured = False
        self._prior: Any = None
        self._previous: Driver | None = None
        self._restored_at = 0.0
        self._verify_task: asyncio.Task | None = None
        self._stop_task: asyncio.Task | None = None
        self._halt = asyncio.Event()

    @property
    def _fastest(self) -> float:
        """The shortest time between updates. `rate` may change during a session."""
        return min(self._easier / self.rate, MAX_INTERVAL)

    @callback
    def _state_changed(self, event: Event[EventStateChangedData]) -> None:
        state = event.data["new_state"]
        if state is None or state.state == STATE_UNAVAILABLE:
            self._dropped_out = True

    @property
    def available(self) -> bool:
        """Whether the light can take commands. Streaming at an offline device can wedge it."""
        state = self.hass.states.get(self.entity_id)
        return state is not None and state.state != STATE_UNAVAILABLE

    def start(self, previous: Driver | None = None) -> None:
        """Capture the light's state and begin sending, in the background.

        `previous` is the stopped driver that last had this light. If its restore is recent,
        HA may still show music colours, so the state it captured is taken over instead.
        """
        self._previous = previous
        self._started = self.hass.async_create_task(self._async_start())

    def _inherit(self) -> bool:
        """Take over the previous driver's captured state if HA's own may be out of date."""
        previous = self._previous
        while previous is not None and not previous._captured:
            previous = previous._previous
        if previous is None or time.monotonic() - previous._restored_at > RESTORE_SETTLE:
            return False
        if type(previous) is not type(self) or (previous.was_on and not self._is_on()):
            # Music never turns a light off, so if it was on and is now off, someone did that.
            return False
        self._prior = previous._prior
        return True

    def _is_on(self) -> bool:
        state = self.hass.states.get(self.entity_id)
        return state is not None and state.state == STATE_ON

    async def _async_start(self) -> None:
        if self._previous is not None and self._previous._stop_task is not None:
            await asyncio.wait([self._previous._stop_task])
        previous = self._previous
        while previous is not None:
            if previous._verify_task is not None:
                previous._verify_task.cancel()
            previous = previous._previous
        while not self._stopped and not self.available:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._halt.wait(), OFFLINE_POLL)
        if self._stopped:
            return
        if not self._inherit():
            self.read_prior()
        self._captured = True
        self._previous = None
        await self.async_prepare()
        if not self._stopped:
            self._unsub_state = async_track_state_change_event(
                self.hass, [self.entity_id], self._state_changed
            )
            self._sender = self.hass.async_create_background_task(
                self._send_loop(), f"music_reactive sender {self.entity_id}"
            )

    def update(self, colour: Colour) -> None:
        """Queue a colour. The next update carries the newest one, at a brightness for them all."""
        if self._sender is None:
            self._levels.clear()  # still waiting for the light: what it missed is over
        self._latest = colour
        self._levels.append(colour.brightness)
        self._wake.set()

    def _take(self, gap: float) -> Colour | None:
        """The colour to send now, `gap` seconds after the previous update.

        Often enough to show beats: as bright as the loudest moment since then, or most beats
        would fall between two updates. Less often: the average, which follows the music's swells.
        """
        colour, levels = self._latest, self._levels
        self._latest, self._levels = None, []
        if colour is None:
            return None
        level = max(levels) if gap <= BEAT_GAP else sum(levels) / len(levels)
        return replace(colour, brightness=level)

    async def _send_loop(self) -> None:
        loop = asyncio.get_running_loop()
        started = loop.time()
        while not self._stopped:
            await self._wake.wait()
            self._wake.clear()
            if self._stopped:
                break
            colour = self._take(loop.time() - started)
            if not self.available:
                continue
            if self._dropped_out:
                # We may have been too much for it, so go easier for the rest of the session.
                self._dropped_out = False
                self._easier *= BACKOFF
                self._interval = max(self._interval, self._fastest)
                _LOGGER.info("%s dropped out; now at most %.1f updates/s", self.entity_id, 1 / self._fastest)
            if colour is None:
                continue
            started = loop.time()
            failed = False
            try:
                await self.async_send(colour)
            except Exception:
                failed = True
                _LOGGER.debug("Send to %s failed", self.entity_id, exc_info=True)
            if self._stopped:
                break
            pause = self._pace(loop.time() - started, failed)
            # wait out the rate limit, but wake at once if the light is being stopped
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._halt.wait(), pause)

    def _pace(self, took: float, failed: bool) -> float:
        """How long to wait after a command that took `took` seconds."""
        if failed or took >= SLOW_COMMAND:
            self._interval = min(self._interval * BACKOFF, MAX_INTERVAL)
            _LOGGER.debug("%s is struggling; next update in %.1f s", self.entity_id, self._interval)
            return self._interval  # counted from now, so the light gets a real rest
        self._interval = max(self._interval * RECOVERY, self._fastest)
        return max(0.0, self._interval - took)

    def stop(self) -> asyncio.Task:
        """Stop sending and restore the light (once; later calls return the same task)."""
        if self._stop_task is None:
            self._stop_task = self.hass.async_create_task(self._async_stop())
        return self._stop_task

    async def _async_stop(self) -> None:
        self._stopped = True
        self._halt.set()
        if self._unsub_state is not None:
            self._unsub_state()
        if self._started is not None:
            await self._started
        if self._sender is not None:
            # Let a command that is already on its way finish first: cancelling it would not
            # stop HA from delivering it, and it could then land after the restore.
            self._wake.set()
            try:
                await asyncio.wait_for(asyncio.shield(self._sender), STOP_GRACE)
            except TimeoutError:
                self._sender.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._sender
        if not self._captured:
            return  # never touched the light
        await self._restore()
        self._verify_task = self.hass.async_create_background_task(
            self._verify_restore(), f"music_reactive verify {self.entity_id}"
        )

    async def _restore(self) -> None:
        try:
            await self.async_restore()
        except Exception:
            _LOGGER.exception("Could not restore %s", self.entity_id)
        self._restored_at = time.monotonic()

    async def _verify_restore(self) -> None:
        """Send the restore again if the light missed it (dropped command, or it was offline)."""
        deadline = time.monotonic() + RESTORE_VERIFY
        retries = matches = 0
        while matches < 2 and time.monotonic() < deadline:
            await asyncio.sleep(RESTORE_CHECK)
            if not self.available:
                matches = 0
                continue
            if self.is_restored():
                matches += 1
                continue
            context = self.hass.states.get(self.entity_id).context
            if context.user_id or context.parent_id or (self.was_on and not self._is_on()):
                return  # a person or an automation has changed the light since
            if retries == RESTORE_RETRIES:
                _LOGGER.warning("%s did not return to its earlier state", self.entity_id)
                return
            matches = 0
            retries += 1
            await self._restore()

    @property
    def was_on(self) -> bool:
        """Whether the light was on before the music."""
        raise NotImplementedError

    def is_restored(self) -> bool:
        """Whether the light is back in its captured state."""
        raise NotImplementedError

    def read_prior(self) -> None:
        """Record the light's current state in _prior."""
        raise NotImplementedError

    async def async_prepare(self) -> None:
        """Get the light ready for colours."""

    async def async_send(self, colour: Colour) -> None:
        raise NotImplementedError

    async def async_restore(self) -> None:
        raise NotImplementedError


class GenericLightDriver(Driver):
    """Any HA light, through light.turn_on."""

    kind = "generic"

    def __init__(self, hass: HomeAssistant, entity_id: str, rate: float) -> None:
        super().__init__(hass, entity_id, rate)
        self._prior: State | None = None
        self._colour = False
        self._effect_tries = 0
        self._effect_tried_at = 0.0

    @property
    def was_on(self) -> bool:
        return self._prior is not None and self._prior.state == STATE_ON

    def is_restored(self) -> bool:
        state, prior = self.hass.states.get(self.entity_id), self._prior
        if prior is None or prior.state != STATE_ON:
            return prior is None or state.state == prior.state
        now, before = (s.attributes.get(ATTR_COLOR_MODE) for s in (state, prior))
        if state.state != STATE_ON or now != before:
            return False
        if effect := _active_effect(prior):
            if _active_effect(state) != effect:
                return False
        elif before in _COLOUR_MODES:  # an effect may change the colour by itself
            now, before = (s.attributes.get(ATTR_HS_COLOR) for s in (state, prior))
            if not _same_colour(now, before):
                return False
        now, before = (s.attributes.get(ATTR_BRIGHTNESS) for s in (state, prior))
        return before is None or (now is not None and abs(now - before) <= 3)

    def read_prior(self) -> None:
        self._prior = self.hass.states.get(self.entity_id)

    async def async_prepare(self) -> None:
        modes = self._prior.attributes.get(ATTR_SUPPORTED_COLOR_MODES) or [] if self._prior else []
        self._colour = any(m in _COLOUR_MODES for m in modes)

    async def async_send(self, colour: Colour) -> None:
        if self._must_end_effect():
            # Takes this update's slot; the colour follows in the next one.
            self._effect_tries += 1
            self._effect_tried_at = time.monotonic()
            data = {ATTR_ENTITY_ID: self.entity_id, ATTR_EFFECT: EFFECT_OFF}
            await self.hass.services.async_call(LIGHT_DOMAIN, SERVICE_TURN_ON, data, blocking=True)
            return
        data: dict[str, Any] = {
            ATTR_ENTITY_ID: self.entity_id,
            ATTR_BRIGHTNESS: max(1, round(colour.brightness * 255)),
        }
        if self._colour:
            data[ATTR_HS_COLOR] = (colour.hue, colour.saturation * 100.0)
        await self.hass.services.async_call(LIGHT_DOMAIN, SERVICE_TURN_ON, data, blocking=True)

    def _must_end_effect(self) -> bool:
        """Whether an effect is running that the light may not leave for a colour by itself.

        Checked while sending, not at the start: a light that was off reports its effect only
        once it is on. Tries are spaced out, because lights can be slow to report the change.
        """
        if self._effect_tries == EFFECT_TRIES:
            return False
        if self._effect_tries and time.monotonic() - self._effect_tried_at < EFFECT_RETRY:
            return False
        state = self.hass.states.get(self.entity_id)
        return _active_effect(state) is not None and EFFECT_OFF in (
            state.attributes.get(ATTR_EFFECT_LIST) or []
        )

    async def async_restore(self) -> None:
        if self._prior is not None:
            await async_reproduce_state(self.hass, [self._prior])
