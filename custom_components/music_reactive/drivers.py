"""Drivers: how a colour reaches one light, and how the light is put back afterwards."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from functools import partial
from typing import Any

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_COLOR_MODE,
    ATTR_HS_COLOR,
    ATTR_SUPPORTED_COLOR_MODES,
    ColorMode,
)
from homeassistant.components.light import DOMAIN as LIGHT_DOMAIN
from homeassistant.const import ATTR_ENTITY_ID, SERVICE_TURN_ON, STATE_ON, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers.entity_component import DATA_INSTANCES
from homeassistant.helpers.state import async_reproduce_state

from .colour import Colour, tuya_music_data

_LOGGER = logging.getLogger(__name__)

# Longest wait for an in-flight command before restoring anyway.
STOP_GRACE = 10.0
# How often to check whether an offline light is back before capturing its state.
OFFLINE_POLL = 1.0
# How long after a restore HA may still show the music colours. Lights behind a hub report
# late: up to 7 s was measured on Matter lights.
RESTORE_SETTLE = 15.0
# After a restore, check this often that it took effect, for up to RESTORE_VERIFY seconds.
RESTORE_CHECK = 3.0
RESTORE_VERIFY = 60.0
RESTORE_RETRIES = 3

_COLOUR_MODES = {
    ColorMode.HS,
    ColorMode.XY,
    ColorMode.RGB,
    ColorMode.RGBW,
    ColorMode.RGBWW,
}


class Driver:
    """Sends the most recent colour at most `rate` times a second (older ones are dropped)."""

    kind = "base"

    def __init__(self, hass: HomeAssistant, entity_id: str, rate: float) -> None:
        self.hass = hass
        self.entity_id = entity_id
        self.rate = rate
        self._latest: Colour | None = None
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
            self._sender = self.hass.async_create_background_task(
                self._send_loop(), f"music_reactive sender {self.entity_id}"
            )

    def update(self, colour: Colour) -> None:
        """Queue a colour; only the latest one is ever sent."""
        self._latest = colour
        self._wake.set()

    async def _send_loop(self) -> None:
        interval = 1.0 / self.rate
        loop = asyncio.get_running_loop()
        while not self._stopped:
            await self._wake.wait()
            self._wake.clear()
            colour, self._latest = self._latest, None
            if self._stopped:
                break
            if colour is None or not self.available:
                continue
            started = loop.time()
            try:
                await self.async_send(colour)
            except Exception:
                _LOGGER.debug("Send to %s failed", self.entity_id, exc_info=True)
            if self._stopped:
                break
            # wait out the rate limit, but wake at once if the light is being stopped
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._halt.wait(), max(0.0, interval - (loop.time() - started)))

    def stop(self) -> asyncio.Task:
        """Stop sending and restore the light (once; later calls return the same task)."""
        if self._stop_task is None:
            self._stop_task = self.hass.async_create_task(self._async_stop())
        return self._stop_task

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
    """Any HA light, through light.turn_on. Slow: most lights manage 1-2 updates a second."""

    kind = "generic"

    def __init__(self, hass: HomeAssistant, entity_id: str, rate: float) -> None:
        super().__init__(hass, entity_id, rate)
        self._prior: State | None = None
        self._colour = False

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
        now, before = (s.attributes.get(ATTR_BRIGHTNESS) for s in (state, prior))
        return before is None or (now is not None and abs(now - before) <= 3)

    def read_prior(self) -> None:
        self._prior = self.hass.states.get(self.entity_id)

    async def async_prepare(self) -> None:
        modes = self._prior.attributes.get(ATTR_SUPPORTED_COLOR_MODES) or [] if self._prior else []
        self._colour = any(m in _COLOUR_MODES for m in modes)

    async def async_send(self, colour: Colour) -> None:
        data: dict[str, Any] = {
            ATTR_ENTITY_ID: self.entity_id,
            ATTR_BRIGHTNESS: max(1, round(colour.brightness * 255)),
        }
        if self._colour:
            data[ATTR_HS_COLOR] = (colour.hue, colour.saturation * 100.0)
        await self.hass.services.async_call(LIGHT_DOMAIN, SERVICE_TURN_ON, data, blocking=True)

    async def async_restore(self) -> None:
        if self._prior is not None:
            await async_reproduce_state(self.hass, [self._prior])


class TuyaMusicDriver(Driver):
    """Tuya lights managed by tuya_local that have a music mode and a music_data dp.

    Frames go straight onto tuya_local's existing connection (no second connection,
    and the device key never leaves tuya_local). Uses tuya_local internals, so
    `probe` checks every attribute it needs and returns None if any is missing.
    """

    kind = "tuya_music"

    def __init__(
        self,
        hass: HomeAssistant,
        entity_id: str,
        rate: float,
        device: Any,
        switch_dp: str | None,
        mode_dp: str,
        music_dp: str,
        default_mode: str,
    ) -> None:
        super().__init__(hass, entity_id, rate)
        self._device = device
        self._switch_dp = switch_dp
        self._mode_dp = mode_dp
        self._music_dp = music_dp
        self._default_mode = default_mode
        self._prior: dict[str, Any] = {}

    @classmethod
    def probe(cls, hass: HomeAssistant, entity_id: str, rate: float) -> TuyaMusicDriver | None:
        """Return a driver if entity_id belongs to a tuya_local device with music mode."""
        component = hass.data.get(DATA_INSTANCES, {}).get(LIGHT_DOMAIN)
        entity = component.get_entity(entity_id) if component else None
        platform = getattr(entity, "platform", None)
        if getattr(platform, "platform_name", None) != "tuya_local":
            return None
        device = getattr(entity, "_device", None)
        needed = ("_children", "_api", "_api_lock", "get_property")
        if device is None or not all(hasattr(device, a) for a in needed):
            _LOGGER.warning("%s: tuya_local internals changed, using the slow path", entity_id)
            return None
        switch_dp = mode_dp = music_dp = None
        default_mode = "white"
        try:
            for child in device._children:
                cfg = child._config
                for dp in cfg.dps():
                    if dp.name == "music_data":
                        music_dp = dp.id
                    elif dp.name == "color_mode":
                        mapping = dp._config.get("mapping", [])
                        values = [m.get("dps_val") for m in mapping]
                        if "music" in values:
                            mode_dp = dp.id
                            default_mode = values[0]
                            switch = cfg.find_dps("switch")
                            switch_dp = switch.id if switch else None
        except AttributeError:
            _LOGGER.warning("%s: tuya_local internals changed, using the slow path", entity_id)
            return None
        if mode_dp is None or music_dp is None:
            return None
        return cls(hass, entity_id, rate, device, switch_dp, mode_dp, music_dp, default_mode)

    @property
    def was_on(self) -> bool:
        return self._switch_dp is None or self._prior.get(self._switch_dp) is not False

    def read_prior(self) -> None:
        dps = [dp for dp in (self._mode_dp, self._switch_dp) if dp is not None]
        self._prior = {dp: self._device.get_property(dp) for dp in dps}

    async def async_prepare(self) -> None:
        props: dict[str, Any] = {self._mode_dp: "music"}
        if self._switch_dp is not None:
            props[self._switch_dp] = True
        await self._device.async_set_properties(props)

    async def async_send(self, colour: Colour) -> None:
        dev = self._device
        async with dev._api_lock:
            await self.hass.async_add_executor_job(
                partial(
                    dev._api.set_value,
                    self._music_dp,
                    tuya_music_data(colour),
                    nowait=True,
                )
            )

    def is_restored(self) -> bool:
        return all(self._device.get_property(dp) == value for dp, value in self._restore_props().items())

    async def async_restore(self) -> None:
        await self._device.async_set_properties(self._restore_props())

    def _restore_props(self) -> dict[str, Any]:
        mode = self._prior.get(self._mode_dp)
        if mode in (None, "music"):
            mode = self._default_mode
        props: dict[str, Any] = {self._mode_dp: mode}
        if self._switch_dp is not None and self._prior.get(self._switch_dp) is False:
            props[self._switch_dp] = False
        return props
