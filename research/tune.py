"""Run music_sync with given args while filming the light; plot sent brightness vs measured light.
usage: py tune.py TAG SECS -- <music_sync args>"""
import cv2, sys, time, os, json, subprocess, numpy as np
d = os.path.dirname(os.path.abspath(__file__))
tag, secs = sys.argv[1], float(sys.argv[2])
extra = sys.argv[sys.argv.index('--') + 1:] if '--' in sys.argv else []
logf = os.path.join(d, 'tune_%s.log' % tag)
cap = cv2.VideoCapture(0, cv2.CAP_DSHOW)
cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*'MJPG'))
cap.set(cv2.CAP_PROP_FRAME_WIDTH, 1920); cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 1080)   # 1080p for higher fps
cap.set(cv2.CAP_PROP_AUTO_EXPOSURE, 0.25); cap.set(cv2.CAP_PROP_AUTO_WB, 0); cap.set(cv2.CAP_PROP_EXPOSURE, -12)
for _ in range(30): cap.read()
e = json.load(open(os.path.join(d, 'ellipse.json')))
cx, cy, r = int(e[0] / 2), int(e[1] / 2), int(max(e[2], e[3]) / 2 * 0.3)
p = subprocess.Popen([sys.executable, os.path.join(d, 'music_sync.py'), '--via-ssh', '--secs', str(secs), '--log', logf] + extra,
                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
t0 = time.time(); meas = []
while time.time() - t0 < secs + 1:
    ok, f = cap.read()
    if ok:
        meas.append((time.time(), float(f[cy - r:cy + r, cx - r:cx + r].reshape(-1, 3).mean(0).max())))
cap.set(cv2.CAP_PROP_AUTO_EXPOSURE, 0.75); cap.release()
print(p.communicate()[0][-300:])
sent = np.array([list(map(float, l.split())) for l in open(logf) if l.strip()])
mt, mv = np.array(meas).T
# analysis window: skip first 5 s (music-mode switch, auto-gain warm-up)
ts = t0 + 5
m = mt > ts; mt, mv = mt[m], mv[m]
s = sent[sent[:, 0] > ts]
# resample both to 20 ms grid
grid = np.arange(max(mt[0], s[0, 0]), min(mt[-1], s[-1, 0]), 0.02)
mv_g = np.interp(grid, mt, mv)
sv_g = s[np.searchsorted(s[:, 0], grid, side='right') - 1, 1]
mn = (mv_g - mv_g.mean()) / (mv_g.std() + 1e-9); sn = (sv_g - sv_g.mean()) / (sv_g.std() + 1e-9)
lags = np.arange(0, 75)  # 0..1.5 s
cc = [np.mean(sn[:len(sn) - L] * mn[L:]) for L in lags]
best = int(np.argmax(cc))
p10, p90 = np.percentile(mv_g, [10, 90])
print('%s: lag %.2fs  corr %.2f  measured light p10 %.0f p90 %.0f (range %.0f%% of p90)  sent p10 %.0f p90 %.0f  updates/s %.1f  beats/s %.1f'
      % (tag, best * 0.02, cc[best], p10, p90, 100 * (p90 - p10) / max(p90, 1), *np.percentile(sv_g, [10, 90]),
         len(s) / (s[-1, 0] - s[0, 0]), s[:, 2].sum() / (s[-1, 0] - s[0, 0])))
# plot last 12 s
W, H = 1400, 300
img = np.zeros((H + 40, W, 3), np.uint8)
w0 = grid[-1] - 12
def X(t): return int((t - w0) / 12 * W)
sel = grid > w0
lag = best * 0.02
pts_s = [(X(t + lag), int(H - v / 1000 * (H - 20) - 10)) for t, v in zip(grid[sel], sv_g[sel])]
mmin, mmax = mv_g.min(), mv_g.max()
pts_m = [(X(t), int(H - (v - mmin) / (mmax - mmin + 1e-9) * (H - 20) - 10)) for t, v in zip(grid[sel], mv_g[sel])]
cv2.polylines(img, [np.array(pts_s)], False, (255, 255, 255), 1)
cv2.polylines(img, [np.array(pts_m)], False, (0, 220, 255), 2)
for t, v, b in s[s[:, 0] > w0]:
    if b: cv2.line(img, (X(t + lag), H), (X(t + lag), H + 10), (0, 0, 255), 2)
cv2.putText(img, '%s  white=sent (shifted by lag %.2fs)  yellow=measured light  red=beats  corr %.2f' % (tag, lag, cc[best]),
            (5, H + 32), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 255, 255), 1)
out = os.path.join(d, 'tune_%s.png' % tag); cv2.imwrite(out, img); print(out)

