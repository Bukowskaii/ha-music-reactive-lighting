"""What Home Assistant needs to recognise a song: fingerprints and levels of the captured sound."""

from __future__ import annotations

import base64
import struct
import threading
import time
from collections import deque

import numpy as np

from .analyzer import Features
from .capture import SAMPLE_RATE

SOUND_RMS = 1e-3
BEAT, SOUND = 1, 2  # bits of the fourth level byte
MOST = 48  # blocks in one frame (1 s); older ones are left out after a stall
_BLOCK = struct.Struct("<I4B")  # fingerprint, bass, whole mix, colour, flags


class Fingerprint:
    """Audio to 32-bit words. Only the signs of level differences count, so the volume doesn't matter."""

    SIZE = 4096

    def __init__(self) -> None:
        self._window = np.hanning(self.SIZE).astype(np.float32)
        freqs = np.fft.rfftfreq(self.SIZE, 1 / SAMPLE_RATE)
        edges = np.searchsorted(freqs, np.geomspace(200, 4000, 34))
        self._first, self._count, self._end = edges[:-1], np.diff(edges), edges[-1]
        self._bit = 1 << np.arange(32, dtype=np.uint64)
        self._audio = np.zeros(self.SIZE, np.float32)
        self._before = [np.zeros(32, np.float32)] * 2

    def word(self, block: np.ndarray) -> int:
        self._audio = np.roll(self._audio, -len(block))
        self._audio[-len(block) :] = block
        power = np.abs(np.fft.rfft(self._audio * self._window)[: self._end]) ** 2
        level = 10 * np.log10(np.add.reduceat(power, self._first) / self._count + 1e-12)
        slope = np.diff(level).astype(np.float32)
        word = int(((slope > self._before[0]) * self._bit).sum())
        self._before = [self._before[1], slope]
        return word


class Listener:
    """Collects the blocks between two frames. While it's off, nothing is kept."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._fingerprint: Fingerprint | None = None
        self._blocks: deque[bytes] = deque(maxlen=MOST)
        self._newest = 0.0

    @property
    def on(self) -> bool:
        return self._fingerprint is not None

    @on.setter
    def on(self, value: bool) -> None:
        with self._lock:
            if value != self.on:
                self._fingerprint = Fingerprint() if value else None
                self._blocks.clear()

    def heard(self, when: float, block: np.ndarray, features: Features) -> None:
        """Take in a captured block (called by the capture thread)."""
        fingerprint = self._fingerprint
        if fingerprint is None:
            return
        loud = float(np.sqrt(np.mean(block * block))) > SOUND_RMS
        levels = (round(255 * x) for x in (features.bass, features.intensity, features.freq))
        packed = _BLOCK.pack(fingerprint.word(block), *levels, BEAT * features.beat | SOUND * loud)
        with self._lock:
            if self._fingerprint is fingerprint:  # not turned off in the meantime
                self._blocks.append(packed)
                self._newest = when

    def take(self) -> dict[str, str | float]:
        """The sound since the last call, as the fields to add to a frame."""
        with self._lock:
            sound = b"".join(self._blocks)
            self._blocks.clear()
            age = time.monotonic() - self._newest
        return {"s": base64.b64encode(sound).decode(), "t": round(age, 3)} if sound else {}
