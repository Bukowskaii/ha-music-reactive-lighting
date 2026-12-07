"""Offline comparison of intensity algorithms on a recorded clip.
usage: py intensity_lab.py clip.npy out.png"""
import sys, numpy as np, cv2
x = np.load(sys.argv[1]); out = sys.argv[2]
SR, HOP, N = 48000, 1024, 2048
win = np.hanning(N).astype(np.float32)
freqs = np.fft.rfftfreq(N, 1 / SR)
edges = np.geomspace(40, 12000, 25)                      # 24 log-spaced bands
bidx = [np.where((freqs >= lo) & (freqs < hi))[0] for lo, hi in zip(edges[:-1], edges[1:])]
centres = np.sqrt(edges[:-1] * edges[1:])
w = np.interp(np.log(centres), np.log([40, 150, 1000, 12000]), [1.6, 1.3, 1.0, 0.7])   # bass emphasis

frames = (len(x) - N) // HOP
dt = HOP / SR
A, B, C, HUE, D, HUE2 = (np.zeros(frames) for _ in range(6))
sec_hist = []; c_hist = []; envd = 0.0
SPEC = np.zeros((24, frames))
loud_max, bass_avg, env_b, peak_b = 0.01, 1e-6, 0.0, 1e-3
mu = None; var = None; prev_db = None; envc = 0.0; cpeak = 1.0
a_tau = np.exp(-dt / 3.0)                                 # 3 s adaptation for per-band stats
for i in range(frames):
    seg = x[i * HOP:i * HOP + N]
    mag = np.abs(np.fft.rfft(seg * win))
    band = np.array([mag[j].mean() if len(j) else 0 for j in bidx]) + 1e-9
    db = 20 * np.log10(band)
    SPEC[:, i] = db
    rms = float(np.sqrt((seg[-HOP:] ** 2).mean()))
    # A: old - rms vs slowly decaying peak
    loud_max = max(rms, loud_max * 0.9995, 0.01); A[i] = min(rms / loud_max, 1) ** 0.7
    # B: previous attempt - fast rms envelope vs peak, gamma 1.6
    env_b = rms if rms > env_b else env_b * 0.87 + rms * 0.13
    peak_b = max(env_b, peak_b * 0.9995, 0.01); B[i] = (env_b / peak_b) ** 1.6
    # C: per-band adaptive z-score (level above each band's own recent norm) + spectral flux (onsets)
    if mu is None: mu, var, prev_db = db.copy(), np.full(24, 36.0), db.copy()
    z = (db - mu) / np.sqrt(var + 1.0)
    mu = a_tau * mu + (1 - a_tau) * db
    var = a_tau * var + (1 - a_tau) * (db - mu) ** 2
    level = float((w * np.clip(z, 0, None)).sum() / w.sum())          # how far above "normal" the spectrum is
    flux = float((w * np.clip(db - prev_db, 0, None)).sum() / w.sum()) # sudden rises = hits
    prev_db = db
    raw = 0.55 * level + 0.45 * flux / 6.0
    envc = raw if raw > envc else envc * 0.85 + raw * 0.15              # instant attack, ~130 ms release
    cpeak = max(envc, cpeak * 0.999, 0.3)
    C[i] = 1 / (1 + np.exp(-6 * (envc / cpeak - 0.45)))                # soft-knee squash -> 0..1
    # frequency mode: spectral centroid (log scale) -> hue (bass=red 0 .. treble=violet 280)
    p = band ** 2
    lc = float((np.log(centres) * p).sum() / p.sum())
    HUE[i] = np.clip((lc - np.log(80)) / (np.log(4000) - np.log(80)), 0, 1) * 280
    # D: section energy (loudness vs last ~20 s, percentile-normalised) blended with C's hit term
    loud_db = float((w * db).sum() / w.sum())
    sec_hist.append(loud_db); sec_hist[:] = sec_hist[-int(20 / dt):]
    if i % 10 == 0 or i < 50:
        lo_, hi_ = np.percentile(sec_hist, [10, 95])
    section = np.clip((loud_db - lo_) / max(hi_ - lo_, 3.0), 0, 1)
    hit = min(1.0, max(0.0, raw / max(cpeak, 0.3)))
    d_raw = 0.5 * section + 0.6 * hit
    envd = d_raw if d_raw > envd else envd * 0.85 + d_raw * 0.15
    D[i] = min(1.0, envd) ** 1.3
    # adaptive frequency hue: centroid vs its own 20 s range, so every song uses the whole wheel
    c_hist.append(lc); c_hist[:] = c_hist[-int(20 / dt):]
    if i % 10 == 0 or i < 50:
        clo, chi = np.percentile(c_hist, [5, 95])
    HUE2[i] = np.clip((lc - clo) / max(chi - clo, 0.2), 0, 1) * 280

def hold10(s):          # what the fan actually gets: 10 Hz sample-and-hold
    k = int(round(0.1 / dt)); return np.repeat(s[::k], k)[:len(s)]
stats = []
for name, s in (('A old rms', A), ('B rms env', B), ('C multiband z+flux', C), ('D section+hits', D)):
    h = hold10(s)
    stats.append('%-20s p10 %.2f  p50 %.2f  p90 %.2f  liveliness %.3f' % (name, *np.percentile(h, [10, 50, 90]), np.abs(np.diff(h[::5])).mean()))
print('\n'.join(stats))

# plot last 12 s
W = 1400; n = int(12 / dt); s0 = frames - n
def row(sig, color, label, H=110):
    img = np.zeros((H, W, 3), np.uint8)
    h = hold10(sig)[s0:]
    pts = np.array([(int(k / n * (W - 1)), int(H - 8 - v * (H - 16))) for k, v in enumerate(h)])
    cv2.polylines(img, [pts], False, color, 1)
    cv2.putText(img, label, (5, 14), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (255, 255, 255), 1)
    return img
sp = SPEC[:, s0:]; sp = np.clip((sp - np.percentile(sp, 5)) / (np.percentile(sp, 99) - np.percentile(sp, 5)), 0, 1)
spec_img = cv2.applyColorMap(cv2.resize((sp[::-1] * 255).astype(np.uint8), (W, 140), interpolation=cv2.INTER_NEAREST), cv2.COLORMAP_MAGMA)
cv2.putText(spec_img, 'spectrogram 40 Hz (bottom) - 12 kHz (top), last 12 s', (5, 14), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (255, 255, 255), 1)
hue_strip = np.zeros((40, W, 3), np.uint8)
hh = hold10(HUE2)[s0:]; vv = hold10(D)[s0:]
for k in range(n):
    xpx = int(k / n * (W - 1))
    hsv = np.uint8([[[int(hh[k] / 2), 255, int(60 + 195 * vv[k])]]])
    hue_strip[:, xpx:xpx + 2] = cv2.cvtColor(hsv, cv2.COLOR_HSV2BGR)[0, 0]
cv2.putText(hue_strip, 'frequency mode preview: hue=spectral centre (adaptive), brightness=D', (5, 14), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (255, 255, 255), 1)
img = cv2.vconcat([spec_img, row(A, (180, 180, 180), 'A old: rms vs slow peak'), row(B, (0, 200, 255), 'B last try: fast rms envelope ^1.6'),
                   row(C, (0, 255, 120), 'C: per-band adaptive z + onset flux, soft knee'),
                   row(D, (255, 120, 255), 'D: section energy (20 s) + hits'), hue_strip])
cv2.imwrite(out, img); print(out)
