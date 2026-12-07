"""Analyzer D: music -> light intensity, frequency position and beats.

Per block of audio it returns
  intensity  0..1  whole-spectrum intensity: section energy (vs the last ~20 s) plus hits
                   (per-band adaptive level + onset flux), instant attack, ~130 ms release
  freq       0..1  spectral centre relative to the song's own recent range (0 = bass),
                   smoothed ~300 ms
  bass       0..1  low end only (below ~150 Hz): kick/bass level against its own last ~5 s,
                   instant attack, ~80 ms release, so it pulses with the kick drum
  beat       bool  bass onset (bass well above its ~0.7 s average), at most one per 180 ms
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass

import numpy as np

BEAT_RATIO = 1.6
BEAT_MIN_LEVEL = 1e-3
BEAT_REFRACTORY = 0.18


@dataclass(frozen=True)
class Features:
    intensity: float
    freq: float
    bass: float
    beat: bool


class Analyzer:
    def __init__(
        self,
        sr: int = 48000,
        hop: int = 1024,
        nfft: int = 2048,
        bands: int = 24,
        fmin: float = 40,
        fmax: float = 12000,
    ) -> None:
        self.sr, self.hop, self.nfft = sr, hop, nfft
        self.dt = hop / sr
        self.win = np.hanning(nfft).astype(np.float32)
        freqs = np.fft.rfftfreq(nfft, 1 / sr)
        edges = np.geomspace(fmin, fmax, bands + 1)
        self.bidx = [np.where((freqs >= lo) & (freqs < hi))[0] for lo, hi in itertools.pairwise(edges)]
        centres = np.sqrt(edges[:-1] * edges[1:])
        self.logc = np.log(centres)
        self.bass = centres < 150
        # bass emphasis: 1.6x at the bottom falling to 0.7x at the top
        self.w = np.interp(self.logc, np.log([40, 150, 1000, 12000]), [1.6, 1.3, 1.0, 0.7])
        self.a3 = np.exp(-self.dt / 3.0)
        self.a_bass = np.exp(-self.dt / 0.7)
        self.hist_n = int(20 / self.dt)
        self.bass_hist_n = int(5 / self.dt)
        self.buf = np.zeros(nfft, np.float32)
        self.reset()

    def reset(self) -> None:
        self.mu = self.var = self.prev = None
        self.env_hit = 0.0
        self.peak_hit = 0.3
        self.env = 0.0
        self.loud_hist: list[float] = []
        self.cent_hist: list[float] = []
        self.lo = self.hi = self.clo = self.chi = 0.0
        self.hue = 0.5
        self.n = 0
        self.bass_avg = 1e-6
        self.since_beat = 1.0
        self.bass_db_hist: list[float] = []
        self.blo = self.bhi = 0.0
        self.bass_env = 0.0

    def process(self, block: np.ndarray) -> Features:
        """block: mono float32 samples, length hop."""
        n = len(block)
        self.buf = np.roll(self.buf, -n)
        self.buf[-n:] = block
        mag = np.abs(np.fft.rfft(self.buf * self.win))
        band = np.array([mag[j].mean() if len(j) else 0.0 for j in self.bidx]) + 1e-9
        db = 20 * np.log10(band)
        w = self.w
        if self.mu is None:
            self.mu, self.var, self.prev = db.copy(), np.full(len(db), 36.0), db.copy()
        z = (db - self.mu) / np.sqrt(self.var + 1.0)
        self.mu = self.a3 * self.mu + (1 - self.a3) * db
        self.var = self.a3 * self.var + (1 - self.a3) * (db - self.mu) ** 2
        level = float((w * np.clip(z, 0, None)).sum() / w.sum())
        flux = float((w * np.clip(db - self.prev, 0, None)).sum() / w.sum())
        self.prev = db
        raw = 0.55 * level + 0.45 * flux / 6.0
        self.env_hit = raw if raw > self.env_hit else self.env_hit * 0.85 + raw * 0.15
        self.peak_hit = max(self.env_hit, self.peak_hit * 0.999, 0.3)
        hit = min(1.0, max(0.0, raw / self.peak_hit))

        # section energy against the last ~20 s
        loud = float((w * db).sum() / w.sum())
        self.loud_hist.append(loud)
        del self.loud_hist[: -self.hist_n]
        p = band**2
        cent = float((self.logc * p).sum() / p.sum())
        self.cent_hist.append(cent)
        del self.cent_hist[: -self.hist_n]
        if self.n % 10 == 0 or self.n < 50:
            self.lo, self.hi = np.percentile(self.loud_hist, [10, 95])
            self.clo, self.chi = np.percentile(self.cent_hist, [5, 95])
        self.n += 1
        section = float(np.clip((loud - self.lo) / max(self.hi - self.lo, 3.0), 0, 1))
        d = 0.5 * section + 0.6 * hit
        self.env = d if d > self.env else self.env * 0.85 + d * 0.15
        intensity = min(1.0, self.env) ** 1.3

        target = float(np.clip((cent - self.clo) / max(self.chi - self.clo, 0.2), 0, 1))
        self.hue += (target - self.hue) * (1 - np.exp(-self.dt / 0.3))

        # low end only: bass level against its own recent range, fast release
        bass_db = float((w[self.bass] * db[self.bass]).sum() / w[self.bass].sum())
        self.bass_db_hist.append(bass_db)
        del self.bass_db_hist[: -self.bass_hist_n]
        if self.n % 5 == 0 or self.n < 50:
            self.blo, self.bhi = np.percentile(self.bass_db_hist, [20, 98])
        b_raw = float(np.clip((bass_db - self.blo) / max(self.bhi - self.blo, 6.0), 0, 1))
        self.bass_env = b_raw if b_raw > self.bass_env else self.bass_env * 0.75 + b_raw * 0.25
        bass_level = self.bass_env**1.5

        bass = float(band[self.bass].mean())
        self.since_beat += self.dt
        beat = (
            bass > BEAT_RATIO * self.bass_avg and bass > BEAT_MIN_LEVEL and self.since_beat >= BEAT_REFRACTORY
        )
        if beat:
            self.since_beat = 0.0
        self.bass_avg = self.a_bass * self.bass_avg + (1 - self.a_bass) * bass
        return Features(
            intensity=float(intensity), freq=float(self.hue), bass=float(bass_level), beat=bool(beat)
        )
