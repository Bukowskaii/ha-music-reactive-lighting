"""Drivers: how a colour reaches one light, and how the light is put back afterwards."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from functools import partial
from typing import Any

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_HS_COLOR,
    ATTR_SUPPORTED_COLOR_MODES,
    ColorMode,
)
from homeassistant.components.light import DOMAIN as LIGHT_DOMAIN
from homeassistant.const import ATTR_ENTITY_ID, SERVICE_TURN_ON
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers.entity_component import DATA_INSTANCES
from homeassistant.helpers.state import async_reproduce_state

from .colour import Colour, tuya_music_data

_LOGGER = logging.getLogger(__name__)

# Longest wait for an in-flight command before restoring anyway.
STOP_GRACE = 10.0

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
        self._stop_task: asyncio.Task | None = None
        self._halt = asyncio.Event()

    def start(self) -> None:
        """Capture the light's state and begin sending, in the background."""
        self._started = self.hass.async_create_task(self._async_start())

    async def _async_start(self) -> None:
        await self.async_capture()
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
            if colour is None:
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
        if self._started is not None:
            await self._started
        if self._sender is not None:
            # Let a command that is already on its way finish first: cancelling it would not
            # stop HA from delivering it, and it could then land after the restore.
            self._halt.set()
            self._wake.set()
            try:
                await asyncio.wait_for(asyncio.shield(self._sender), STOP_GRACE)
            except TimeoutError:
                self._sender.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._sender
        try:
            await self.async_restore()
        except Exception:
            _LOGGER.exception("Could not restore %s", self.entity_id)

    async def async_capture(self) -> None:
        raise NotImplementedError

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

    async def async_capture(self) -> None:
        self._prior = self.hass.states.get(self.entity_id)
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

    async def async_capture(self) -> None:
        dev = self._device
        self._prior = {self._mode_dp: dev.get_property(self._mode_dp)}
        props: dict[str, Any] = {self._mode_dp: "music"}
        if self._switch_dp is not None:
            self._prior[self._switch_dp] = dev.get_property(self._switch_dp)
            props[self._switch_dp] = True
        await dev.async_set_properties(props)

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

    async def async_restore(self) -> None:
        mode = self._prior.get(self._mode_dp)
        if mode in (None, "music"):
            mode = self._default_mode
        props: dict[str, Any] = {self._mode_dp: mode}
        if self._switch_dp is not None and self._prior.get(self._switch_dp) is False:
            props[self._switch_dp] = False
        await self._device.async_set_properties(props)
