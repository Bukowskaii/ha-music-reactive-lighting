"""Music -> light intensity analyser (algorithm "D").

Per block of audio returns:
  intensity  0..1  whole-spectrum intensity: section energy (vs last ~20 s) + hits
                   (per-band adaptive level + onset flux), instant attack / ~130 ms release
  freq_hue   0..280 spectral centre mapped onto the colour wheel relative to the song's own
                   recent range (bass = red ... treble = violet), smoothed ~300 ms
"""
import numpy as np


class Analyzer:
    def __init__(self, sr=48000, hop=1024, nfft=2048, bands=24, fmin=40, fmax=12000):
        self.sr, self.hop, self.nfft = sr, hop, nfft
        self.dt = hop / sr
        self.win = np.hanning(nfft).astype(np.float32)
        freqs = np.fft.rfftfreq(nfft, 1 / sr)
        edges = np.geomspace(fmin, fmax, bands + 1)
        self.bidx = [np.where((freqs >= lo) & (freqs < hi))[0] for lo, hi in zip(edges[:-1], edges[1:])]
        self.logc = np.log(np.sqrt(edges[:-1] * edges[1:]))
        self.w = np.interp(self.logc, np.log([40, 150, 1000, 12000]), [1.6, 1.3, 1.0, 0.7])  # bass emphasis
        self.a3 = np.exp(-self.dt / 3.0)
        self.hist_n = int(20 / self.dt)
        self.buf = np.zeros(nfft, np.float32)
        self.reset()

    def reset(self):
        self.mu = self.var = self.prev = None
        self.env_hit = 0.0; self.peak_hit = 0.3; self.env = 0.0
        self.loud_hist, self.cent_hist = [], []
        self.lo = self.hi = self.clo = self.chi = None
        self.hue = 140.0; self.n = 0

    def process(self, block):
        """block: mono float32 samples of length hop. Returns (intensity, freq_hue)."""
        self.buf = np.roll(self.buf, -len(block)); self.buf[-len(block):] = block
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
        # section energy vs the last ~20 s
        loud = float((w * db).sum() / w.sum())
        self.loud_hist.append(loud); del self.loud_hist[:-self.hist_n]
        p = band ** 2
        cent = float((self.logc * p).sum() / p.sum())
        self.cent_hist.append(cent); del self.cent_hist[:-self.hist_n]
        if self.n % 10 == 0 or self.n < 50:
            self.lo, self.hi = np.percentile(self.loud_hist, [10, 95])
            self.clo, self.chi = np.percentile(self.cent_hist, [5, 95])
        self.n += 1
        section = float(np.clip((loud - self.lo) / max(self.hi - self.lo, 3.0), 0, 1))
        d = 0.5 * section + 0.6 * hit
        self.env = d if d > self.env else self.env * 0.85 + d * 0.15
        intensity = min(1.0, self.env) ** 1.3
        target = float(np.clip((cent - self.clo) / max(self.chi - self.clo, 0.2), 0, 1) * 280)
        self.hue += (target - self.hue) * (1 - np.exp(-self.dt / 0.3))     # ~300 ms smoothing
        return intensity, self.hue
