"""A steady click for tuning a light's delay: the light should flash exactly when it sounds.

The client finds its own click in the captured sound, and works out from that when the next ones come.
So the flashes run on the same clock as the levels of a known song, and a delay that is right for the
click is right for music too, whatever the speakers add.
"""

from __future__ import annotations

import math
import threading
import time
from collections import deque

import numpy as np

from .capture import BLOCK, SAMPLE_RATE, output

PERIOD = 2.0  # seconds from one click to the next; leaves a slow light time to rest
FLASH = 0.5  # how long the light stays bright
MATCH = 0.7  # how much a sound must look like the click (1 = exactly)
LOST = 6.5  # give up after this long without hearing a click
KEEP = 8  # clicks used to work out the next one
DRAIN = PERIOD + 0.5  # this long after stopping, the last click has certainly been captured

_t = np.arange(round(0.02 * SAMPLE_RATE)) / SAMPLE_RATE
CLICK = (0.4 * np.sin(2 * np.pi * 1000 * _t) * np.exp(-_t / 0.006)).astype(np.float32)
_ENERGY = float(np.sum(CLICK * CLICK))
# A song's levels carry the moment at which their block of sound ended, so half a block late on average.
_HALF_BLOCK = BLOCK / 2 / SAMPLE_RATE


class Clicks(threading.Thread):
    """Plays the click on an output device until stopped."""

    def __init__(self, device: str | None) -> None:
        super().__init__(daemon=True, name="mrl-clicks")
        self._device = device
        self._done = threading.Event()
        self._error = ""
        self._last_heard = time.monotonic()
        self._tail = np.zeros(len(CLICK) - 1, np.float32)
        self._heard: deque[tuple[int, float]] = deque(maxlen=KEEP)  # number and moment of each click
        # The moment of the last click and the time between two. Replaced as a whole by the capture thread.
        self._line: tuple[float, float] | None = None

    def run(self) -> None:
        sound = np.zeros(round(PERIOD * SAMPLE_RATE), np.float32)
        sound[: len(CLICK)] = CLICK
        try:
            with output(self._device).player(samplerate=SAMPLE_RATE, blocksize=4 * BLOCK) as player:
                while not self._done.is_set():
                    player.play(sound)
        except (Exception, SystemExit) as e:  # SystemExit: the device is gone
            self._error = f"Cannot play the click: {e}"

    def stop(self) -> None:
        self._done.set()

    @property
    def error(self) -> str:
        if not self._error and time.monotonic() - self._last_heard > LOST:
            return (
                "Calibration stopped: the click isn't in the captured sound. If you changed the output "
                "device, restart mrl-client; otherwise check --device"
            )
        return self._error

    @property
    def known(self) -> bool:
        """Whether a click was heard, so that the next ones can be predicted."""
        return self._line is not None

    def hear(self, when: float, block: np.ndarray) -> None:
        """Look for a click in a captured block (called by the capture thread)."""
        sound = np.concatenate([self._tail, block])
        self._tail = sound[len(sound) - len(self._tail) :]
        energy = np.concatenate([[0.0], np.cumsum(sound.astype(np.float64) ** 2)])
        energy = np.maximum(energy[len(CLICK) :] - energy[: -len(CLICK)], 0.0)
        match = np.correlate(sound, CLICK, "valid") / np.sqrt(energy * _ENERGY + 1e-12)
        start = int(np.argmax(match))
        if match[start] >= MATCH:
            self._add(when - (len(sound) - start) / SAMPLE_RATE + _HALF_BLOCK)

    def _add(self, moment: float) -> None:
        number = 0
        if self._heard:
            before, last = self._heard[-1]
            number = before + round((moment - last) / PERIOD)
            if number == before:
                return  # the same click, or another sound right after it
            if abs(moment - last - (number - before) * PERIOD) > 0.1 * PERIOD * (number - before):
                self._heard.clear()  # the sound stalled: start again from here
        self._last_heard = time.monotonic()
        self._heard.append((number, moment))
        if len(self._heard) == 1:
            self._line = moment, PERIOD
            return
        # Some sound systems stretch the silence between two clicks a little, and the moment a block arrives
        # varies, so fit a line through the last few.
        numbers, moments = np.array(self._heard).T
        period, first = np.polyfit(numbers - number, moments - moment, 1)
        self._line = moment + float(first), float(period)

    def flash(self, moment: float) -> tuple[bool, float, float]:
        """Whether the light should be bright at `moment`, since when and until when."""
        last, period = self._line
        click = last + math.floor((moment - last) / period) * period
        if moment - click < FLASH:
            return True, click, click + FLASH
        return False, click + FLASH, click + period
