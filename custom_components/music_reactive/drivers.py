"""Drivers: how a colour reaches one light, and how the light is put back afterwards."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import time
from collections import deque
from collections.abc import Awaitable
from dataclasses import replace
from typing import Any

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_BRIGHTNESS_PCT,
    ATTR_COLOR_MODE,
    ATTR_EFFECT,
    ATTR_EFFECT_LIST,
    ATTR_HS_COLOR,
    ATTR_SUPPORTED_COLOR_MODES,
    ATTR_TRANSITION,
    EFFECT_OFF,
    ColorMode,
)
from homeassistant.components.light import DOMAIN as LIGHT_DOMAIN
from homeassistant.const import (
    ATTR_AREA_ID,
    ATTR_DEVICE_ID,
    ATTR_ENTITY_ID,
    EVENT_CALL_SERVICE,
    SERVICE_TOGGLE,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    STATE_ON,
    STATE_UNAVAILABLE,
)
from homeassistant.core import (
    CALLBACK_TYPE,
    Context,
    Event,
    EventStateChangedData,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.state import async_reproduce_state

from .colour import Colour
from .const import MAX_FRAMES_PER_SECOND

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
# Brightness changes worth an update, as a share of what the light's settings let the music move...
RISE = 0.15
FALL = 0.12
MIN_SWING = 0.05
# ...and colour changes, as a distance on the colour wheel (its radius is 100).
COLOUR_STEP = 10.0
# Send at least this often (seconds) even if nothing changed: a light can miss a command.
REFRESH = 1.0
# Most brightness values kept between two updates: MAX_INTERVAL at the highest frame rate.
MAX_LEVELS = round(MAX_INTERVAL * MAX_FRAMES_PER_SECOND)
# How often to check whether a light that is off or offline has come on, so it can join.
ON_POLL = 1.0
# How long a light that just came on gets to report its new look before that is captured.
ON_SETTLE = 2.0
# After a call to turn the light off (and its fade), how long to wait for HA to show it as off.
# Lights behind a hub report late (3.2 s was measured), and an update sent in the meantime would
# turn it back on.
OFF_SETTLE = 10.0
# A light that gets "turn off" within this time after a command of ours may still finish that command
# and come on again (after 2.7 s was measured). So check this often, this many times, and repeat the
# "turn off" at most so often.
OFF_RACE = 5.0
OFF_CHECK = 2.0
OFF_CHECKS = 3
OFF_RETRIES = 2
# How long after a restore HA may still show the music colours. Lights behind a hub report
# late: up to 7 s was measured on Matter lights.
RESTORE_SETTLE = 15.0
# After a restore, check this often that it took effect, for up to RESTORE_VERIFY seconds.
RESTORE_CHECK = 3.0
RESTORE_VERIFY = 60.0
RESTORE_RETRIES = 3
# When Home Assistant shuts down, wait up to this long until a light is seen to be back.
SHUTDOWN_CHECK = 10.0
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


def _is_zero(value: Any) -> bool:
    try:
        return float(value) == 0
    except (TypeError, ValueError):
        return False


def _same_colour(now: tuple[float, float] | None, before: tuple[float, float] | None) -> bool:
    """Whether two hs colours are close on the colour wheel (hue means little near white)."""
    if now is None or before is None:
        return before is None
    return _colour_distance(now, before) <= COLOUR_TOLERANCE


def _colour_distance(a: tuple[float, float], b: tuple[float, float]) -> float:
    """How far apart two hs colours are on the colour wheel, whose radius is 100."""
    x, y = ((s * math.cos(math.radians(h)), s * math.sin(math.radians(h))) for h, s in (a, b))
    return math.dist(x, y)


def _hs(colour: Colour) -> tuple[float, float]:
    return (colour.hue, colour.saturation * 100.0)


class Driver:
    """Sends colours at most `rate` times a second, and less often to a light that struggles.

    Only to a light that is on: music never turns a light on, and one that is turned off stays off.
    """

    kind = "base"

    def __init__(self, hass: HomeAssistant, entity_id: str, rate: float) -> None:
        self.hass = hass
        self.entity_id = entity_id
        self.rate = rate
        self._latest: Colour | None = None
        self._shown: Colour | None = None  # what we last sent; None if the light may not show it
        # brightness of every colour since we last looked at them
        self._levels: deque[float] = deque(maxlen=MAX_LEVELS)
        self._interval = 1.0 / rate  # current time between updates
        self._cadence = 0.0  # from the last command to the first moment another may follow
        self._easier = 1.0  # grows each time the light drops out
        self._dropped_out = False
        self._off_until = 0.0  # someone is turning the light off: send nothing until then
        self._off_again: float | None = None  # the fade of that call, if ours may land after it
        self._off_check: asyncio.Task | None = None
        self._sending = False
        self._sent_at = -math.inf  # when our last command ended
        self._idle = asyncio.Event()  # no command of ours is on its way
        self._idle.set()
        self._context = Context()  # tells our own commands from other people's
        self._unsub_calls: CALLBACK_TYPE | None = None
        self._unsub_state: CALLBACK_TYPE | None = None
        self._enrolled = True
        self._wake = asyncio.Event()
        self._sender: asyncio.Task | None = None
        self._started: asyncio.Task | None = None
        self._stopped = False
        self._captured = False
        self._prior: Any = None
        self._previous: Driver | None = None
        self._restored_at = 0.0
        self._new_look = False  # someone else has turned the light on since our last restore
        self._verify_task: asyncio.Task | None = None
        self._checked = asyncio.Event()  # the restore was seen to work, or there is no more to do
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
            self._drop_pending()
        elif state.state != STATE_ON:
            # This may be an old report, so it doesn't end the wait in _off_until.
            self._restored_at = 0.0  # whoever turns it on again decides how it looks
            self._drop_pending()  # and it won't show what we sent before

    @callback
    def _service_called(self, event: Event) -> None:
        """Hold back as soon as someone turns the light off, before HA hears back from it."""
        if event.data["domain"] != LIGHT_DOMAIN or event.context.id == self._context.id:
            return
        service, data = event.data["service"], event.data["service_data"]
        if service not in (SERVICE_TURN_ON, SERVICE_TURN_OFF, SERVICE_TOGGLE) or not self._is_target(data):
            return
        self._drop_pending()  # it may not look like what we sent any more
        dark = _is_zero(data.get(ATTR_BRIGHTNESS)) or _is_zero(data.get(ATTR_BRIGHTNESS_PCT))  # means off
        if (service == SERVICE_TURN_ON and not dark) or (service == SERVICE_TOGGLE and not self._is_on()):
            self._off_until, self._off_again = 0.0, None
            self._stop_off_check()
            self._restored_at = 0.0  # it may have a new look now
            self._new_look = True
            return
        fade = 0.0
        with contextlib.suppress(TypeError, ValueError):
            fade = float(data.get(ATTR_TRANSITION) or 0)
        self._off_until = time.monotonic() + fade + OFF_SETTLE
        self._stop_off_check()
        if self._sending:
            # That command may reach the light after this one and turn it back on.
            self._off_again = fade
        elif time.monotonic() - self._sent_at < OFF_RACE:
            self._start_off_check(fade)

    def _is_target(self, data: dict[str, Any]) -> bool:
        """Whether a call with this service data is for this light (as HA resolves targets)."""

        def named(key: str) -> set[str]:
            return {i.strip() for part in cv.ensure_list(data.get(key)) for i in str(part).split(",")}

        names, groups = named(ATTR_ENTITY_ID), set()
        while new := {n for n in names if n.startswith("group.")} - groups:
            groups |= new
            for state in filter(None, map(self.hass.states.get, new)):
                names |= set(state.attributes.get(ATTR_ENTITY_ID) or [])
        if names & {self.entity_id, "all"}:
            return True
        entity = er.async_get(self.hass).async_get(self.entity_id)
        if entity is None or entity.hidden_by or entity.entity_category:
            return False  # only a call that names it reaches it
        device = dr.async_get(self.hass).async_get(entity.device_id) if entity.device_id else None
        area_id = entity.area_id or (device.area_id if device else None)
        area = ar.async_get(self.hass).async_get_area(area_id) if area_id else None
        labels = entity.labels | (device.labels if device else set()) | (area.labels if area else set())
        return bool(
            entity.device_id in named(ATTR_DEVICE_ID)
            or area_id in named(ATTR_AREA_ID)
            or (area is not None and area.floor_id in named("floor_id"))
            or labels & named("label_id")
        )

    @property
    def available(self) -> bool:
        """Whether the light can take commands. Streaming at an offline device can wedge it."""
        state = self.hass.states.get(self.entity_id)
        return state is not None and state.state != STATE_UNAVAILABLE

    def _may_send(self) -> bool:
        return self._is_on() and time.monotonic() >= self._off_until

    @callback
    def listen(self) -> None:
        """Hear when someone turns the light off, also before the music starts."""
        self._enrolled = True
        if self._unsub_calls is None:
            self._unsub_calls = self.hass.bus.async_listen(EVENT_CALL_SERVICE, self._service_called)

    @callback
    def release(self) -> None:
        """The light is no longer enrolled: stop listening, once a restore has been checked."""
        self._enrolled = False
        if self._previous is not None:
            self._previous.release()
        if all(task is None or task.done() for task in (self._stop_task, self._verify_task)):
            self._unsubscribe()

    def start(self, previous: Driver | None = None) -> None:
        """Capture the light's state and begin sending, in the background.

        `previous` is the stopped driver that last had this light. If its restore is recent,
        HA may still show music colours, so the state it captured is taken over instead.
        """
        self._previous = previous
        if previous is not None:
            self._off_until = previous._off_until
        self.listen()
        # In the background: a light may stay off for hours, and HA waits for ordinary tasks.
        self._started = self.hass.async_create_background_task(
            self._async_start(), f"music_reactive start {self.entity_id}"
        )

    def _inherit(self) -> bool:
        """Take over the previous driver's captured state if HA's own may be out of date."""
        previous = self._previous
        if previous is None or time.monotonic() - previous._restored_at > RESTORE_SETTLE:
            return False
        if type(previous) is not type(self):
            return False
        self._prior = previous._prior
        return True

    def _is_on(self) -> bool:
        state = self.hass.states.get(self.entity_id)
        return state is not None and state.state == STATE_ON

    async def _async_start(self) -> None:
        previous = self._previous
        if previous is not None:
            if previous._stop_task is not None:
                await asyncio.wait([previous._stop_task])
            if not previous._captured:
                # It never touched the light, so only the one before it matters (if any).
                self._take_off_check(previous)
                previous = self._previous = previous._previous
        if previous is not None:
            await previous._idle.wait()  # its restore must not land after what we or others do next
        if self._stopped:
            return  # and leave the check of that restore running
        if previous is not None:
            if previous._verify_task is not None:
                previous._verify_task.cancel()
            self._take_off_check(previous)
        waited = was_off = False
        while not self._stopped and (waited or not self._may_send()):
            waited = not self._may_send()
            was_off |= self.available and not self._is_on()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._halt.wait(), ON_POLL if waited else ON_SETTLE)
        if self._stopped:
            return
        if was_off or not self._inherit():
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
        elif not self._may_send():
            self._drop_pending()
            return
        self._latest = colour
        self._levels.append(colour.brightness)
        self._wake.set()

    def _drop_pending(self) -> None:
        self._latest = None
        self._levels.clear()
        self._shown = None

    def _take(self, gap: float) -> Colour | None:
        """The colour to send now, `gap` seconds after the previous update, or None to send nothing.

        Changes nobody would notice are skipped, so that a beat finds the light free. A light quick
        enough to show beats jumps to the loudest moment since the last look, or most beats would
        fall between two updates. A slower one gets the average, which follows the music's swells.
        """
        colour, self._latest = self._latest, None
        if colour is None:
            return None
        quick = max(self._cadence, self._fastest) <= BEAT_GAP
        if quick:
            level = max(self._levels)
            if self._shown is not None and not self._is_brighter(colour, level):
                level = self._levels[-1]
        else:
            level = sum(self._levels) / len(self._levels)
        colour = replace(colour, brightness=level)
        if gap < REFRESH and not self._is_noticeable(colour):
            if quick:
                self._levels.clear()
            return None
        self._levels.clear()
        return colour

    def _is_brighter(self, colour: Colour, level: float) -> bool:
        return level - self._shown.brightness >= RISE * max(colour.swing, MIN_SWING)

    def _is_noticeable(self, colour: Colour) -> bool:
        """Whether a colour differs visibly from what the light shows."""
        if self._shown is None or self._is_brighter(colour, colour.brightness):
            return True
        fall = self._shown.brightness - colour.brightness
        return fall >= FALL * max(colour.swing, MIN_SWING) or self._needs_colour(colour)

    def _needs_colour(self, colour: Colour) -> bool:
        """Whether the light should get its hue and saturation, whatever the brightness does."""
        return False

    async def _send_loop(self) -> None:
        loop = asyncio.get_running_loop()
        started = due = -math.inf
        while not self._stopped:
            await self._wake.wait()
            # Wait out the rate limit, which may be lowered meanwhile, but wake at once if the light is
            # being stopped.
            while not self._stopped and (left := max(due, started + self._fastest) - loop.time()) > 0:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._halt.wait(), left)
            self._wake.clear()
            if self._stopped:
                break
            colour = self._take(loop.time() - started)
            if not self._may_send():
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
            self._shown = colour
            try:
                await self._command(self.async_send(colour))
            except Exception:
                failed = True
                self._shown = None
                _LOGGER.debug("Send to %s failed", self.entity_id, exc_info=True)
            pause = self._pace(loop.time() - started, failed)
            due = loop.time() + pause
            self._cadence = due - started

    async def _command(self, command: Awaitable[None]) -> None:
        """Send a command of ours, then repeat a "turn off" that came while it was on its way."""
        self._sending = True
        self._idle.clear()
        try:
            await command
        finally:
            self._sending = False
            self._sent_at = time.monotonic()
            try:
                if self._off_again is not None:
                    fade, self._off_again = self._off_again, None
                    self._start_off_check(fade)
                    await self._turn_off_again(fade)
            finally:
                self._idle.set()

    @callback
    def _start_off_check(self, fade: float) -> None:
        self._stop_off_check()
        self._off_check = self.hass.async_create_background_task(
            self._check_off(fade), f"music_reactive off check {self.entity_id}"
        )

    @callback
    def _stop_off_check(self) -> None:
        if self._off_check is not None:
            self._off_check.cancel()

    def _take_off_check(self, previous: Driver) -> None:
        """Listen in place of the previous driver, and go on with its check."""
        self._sent_at = max(self._sent_at, previous._sent_at)
        if previous._off_check is not None and not previous._off_check.done():
            self._start_off_check(max(0.0, previous._off_until - OFF_SETTLE - time.monotonic()))
        previous._unsubscribe()

    async def _check_off(self, fade: float) -> None:
        """Turn the light off again if it comes back on by itself. Ends when someone turns it on."""
        await asyncio.sleep(fade)
        retries = 0
        for _ in range(OFF_CHECKS):
            await asyncio.sleep(OFF_CHECK)
            if self._is_on() and retries < OFF_RETRIES:
                retries += 1
                await self._turn_off_again()

    async def _turn_off_again(self, fade: float = 0.0) -> None:
        """Repeat someone's "turn off" that a command of ours may have undone."""
        self._off_until = time.monotonic() + fade + OFF_SETTLE
        data = {ATTR_ENTITY_ID: self.entity_id} | ({ATTR_TRANSITION: fade} if fade else {})
        try:
            await self.hass.services.async_call(
                LIGHT_DOMAIN, SERVICE_TURN_OFF, data, blocking=True, context=self._context
            )
        except Exception:
            _LOGGER.debug("Could not turn %s off again", self.entity_id, exc_info=True)

    def _unsubscribe(self) -> None:
        self._enrolled = False
        self._rest()

    def _rest(self) -> None:
        """Done with the light. Until the next driver takes over, only listen for it being turned off."""
        if self._unsub_state is not None:
            self._unsub_state()
            self._unsub_state = None
        if not self._enrolled and self._unsub_calls is not None:
            self._unsub_calls()
            self._unsub_calls = None
            self._stop_off_check()  # we wouldn't hear any more that someone turns it on

    def _pace(self, took: float, failed: bool) -> float:
        """How long to wait after a command that took `took` seconds."""
        if failed or took >= SLOW_COMMAND:
            self._interval = min(max(self._interval * BACKOFF, self._fastest), MAX_INTERVAL)
            _LOGGER.debug("%s is struggling; next update in %.1f s", self.entity_id, self._interval)
            return self._interval  # counted from now, so the light gets a real rest
        self._interval = max(self._interval * RECOVERY, self._fastest)
        return max(0.0, self._interval - took)

    def stop(self) -> asyncio.Task:
        """Stop sending and restore the light (once; later calls return the same task)."""
        if self._stop_task is None:
            self._stop_task = self.hass.async_create_task(self._async_stop())
        return self._stop_task

    async def settle(self) -> None:
        """Stop, and wait until the light is seen to be back, because nobody can check it later."""
        await self.stop()
        if self._previous is not None:
            await self._previous.settle()  # we never took over, so its restore is the one that counts
        if self._verify_task is not None and self._is_on() and time.monotonic() >= self._off_until:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._checked.wait(), SHUTDOWN_CHECK)

    async def _async_stop(self) -> None:
        self._stopped = True
        self._halt.set()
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
        if self.available and not self._is_on():
            # Music never turns a light off, so someone did. Restoring would turn it back on.
            self._off_until = 0.0
            self._rest()
            return
        if not self._captured:
            self._rest()
            return  # never touched the light
        if time.monotonic() < self._off_until:
            self._restored_at = self._off_until  # on its way off; restored below if that fails
            self._new_look = False
        else:
            await self._restore()
        self._verify_task = self.hass.async_create_background_task(
            self._verify_restore(), f"music_reactive verify {self.entity_id}"
        )

    async def _restore(self) -> None:
        self._new_look = False
        try:
            await self._command(self.async_restore())
        except Exception:
            _LOGGER.exception("Could not restore %s", self.entity_id)
        self._restored_at = 0.0 if self._new_look else time.monotonic()

    async def _verify_restore(self) -> None:
        """Send the restore again if the light missed it (dropped command, or it was offline)."""
        try:
            await self._async_verify_restore()
            # Keep watching for as long as the next session may take over the captured look.
            self._checked.set()
            await asyncio.sleep(max(0.0, self._restored_at + RESTORE_SETTLE - time.monotonic()))
        finally:
            self._checked.set()
            self._rest()

    async def _async_verify_restore(self) -> None:
        deadline = time.monotonic() + RESTORE_VERIFY
        retries = matches = 0
        while matches < 2 and time.monotonic() < deadline:
            await asyncio.sleep(RESTORE_CHECK)
            if self._new_look:
                return  # someone has changed the light since
            if time.monotonic() < self._off_until:
                matches, deadline = 0, self._off_until + RESTORE_VERIFY
                continue
            if not self.available:
                matches = 0
                continue
            if self.is_restored():
                matches += 1  # once isn't enough: a music command may still land after the restore
                continue
            context = self.hass.states.get(self.entity_id).context
            if context.user_id or context.parent_id or not self._is_on():
                return  # a person or an automation has changed the light since
            if retries == RESTORE_RETRIES:
                _LOGGER.warning("%s did not return to its earlier state", self.entity_id)
                return
            matches = 0
            retries += 1
            await self._restore()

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
        self._hue_shown: tuple[float, float] | None = None  # the last hue and saturation sent
        self._hue_sent_at = 0.0

    def is_restored(self) -> bool:
        state, prior = self.hass.states.get(self.entity_id), self._prior
        if prior is None:
            return True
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
            self._hue_shown = None
            await self._turn_on({ATTR_ENTITY_ID: self.entity_id, ATTR_EFFECT: EFFECT_OFF})
            self._shown = None
            return
        data: dict[str, Any] = {
            ATTR_ENTITY_ID: self.entity_id,
            ATTR_BRIGHTNESS: max(1, round(colour.brightness * 255)),
        }
        # Many lights take brightness and colour as two commands, so a beat gets through sooner
        # without a colour that is already there.
        if self._needs_colour(colour):
            self._hue_shown, self._hue_sent_at = _hs(colour), time.monotonic()
            data[ATTR_HS_COLOR] = self._hue_shown
        try:
            await self._turn_on(data)
        except Exception:
            self._hue_shown = None
            raise

    def _drop_pending(self) -> None:
        super()._drop_pending()
        self._hue_shown = None

    def _is_noticeable(self, colour: Colour) -> bool:
        return super()._is_noticeable(colour) or self._must_end_effect()

    def _needs_colour(self, colour: Colour) -> bool:
        return self._colour and (
            self._hue_shown is None
            or _colour_distance(_hs(colour), self._hue_shown) >= COLOUR_STEP
            or time.monotonic() - self._hue_sent_at >= REFRESH
        )

    async def _turn_on(self, data: dict[str, Any]) -> None:
        await self.hass.services.async_call(
            LIGHT_DOMAIN, SERVICE_TURN_ON, data, blocking=True, context=self._context
        )

    def _must_end_effect(self) -> bool:
        """Whether an effect is running that the light may not leave for a colour by itself.

        Checked while sending, because the first try can get lost. Tries are spaced out, because
        lights can be slow to report the change.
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
            await async_reproduce_state(self.hass, [self._prior], context=self._context)
