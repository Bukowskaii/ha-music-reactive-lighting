import cv2, sys, time, os, json, subprocess, threading, numpy as np
d = os.path.dirname(os.path.abspath(__file__))
seq = open(os.path.join(d, 'synthseq.py')).read()
cap = cv2.VideoCapture(0, cv2.CAP_DSHOW)
cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*'MJPG'))
cap.set(cv2.CAP_PROP_FRAME_WIDTH, 1920); cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 1080)
cap.set(cv2.CAP_PROP_AUTO_EXPOSURE, 0.25); cap.set(cv2.CAP_PROP_AUTO_WB, 0); cap.set(cv2.CAP_PROP_EXPOSURE, -11)
for _ in range(30): cap.read()
e = json.load(open(os.path.join(d, 'ellipse.json')))
cx, cy, r = int(e[0] / 2), int(e[1] / 2), int(max(e[2], e[3]) / 2 * 0.3)
out = {}
def run():
    # MRL_RUNNER: command that runs a Python script from stdin where the device is reachable
    p = subprocess.run(os.environ.get('MRL_RUNNER', sys.executable + ' -u -').split(),
                       input=seq, capture_output=True, text=True, timeout=200)
    out['log'] = p.stdout + p.stderr
th = threading.Thread(target=run); th.start()
meas = []
while th.is_alive():
    ok, f = cap.read()
    if ok: meas.append((time.time(), float(f[cy - r:cy + r, cx - r:cx + r].reshape(-1, 3).mean(0).max())))
cap.set(cv2.CAP_PROP_AUTO_EXPOSURE, 0.75); cap.release()
print(out['log'])
# Pi clock vs PC clock: both NTP-synced; offsets of ~10 ms are fine at this scale
marks = [(float(l.split()[0]), l.split(None, 1)[1].strip()) for l in out['log'].splitlines() if l[:1].isdigit()]
mt, mv = np.array(meas).T
print('fps %.1f  saturation frames %d' % (len(mt) / (mt[-1] - mt[0]), int((mv >= 254).sum())))
for (t, m), (t2, _) in zip(marks, marks[1:]):
    sel = (mt > t) & (mt < t2)
    if sel.sum(): print('%-14s min %5.1f  max %5.1f  p10 %5.1f  p90 %5.1f' % (m, mv[sel].min(), mv[sel].max(), *np.percentile(mv[sel], [10, 90])))
# plot, one row per mode
W, H = 1600, 220
rows = []
for mode in (0, 1):
    ms = [(t, m) for t, m in marks if m.startswith('mode%d' % mode)]
    t0 = ms[0][0]; t1 = [t for t, m in marks if t > ms[-1][0]][0]
    img = np.zeros((H + 30, W, 3), np.uint8)
    sel = (mt >= t0) & (mt <= t1)
    X = lambda t: int((t - t0) / (t1 - t0) * (W - 1))
    pts = [(X(t), int(H - v / 255 * (H - 10) - 5)) for t, v in zip(mt[sel], mv[sel])]
    cv2.polylines(img, [np.array(pts)], False, (0, 220, 255), 1)
    for t, m in ms:
        cv2.line(img, (X(t), 0), (X(t), H), (90, 90, 90), 1)
        cv2.putText(img, m.split()[1], (X(t) + 3, H + 20), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (255, 255, 255), 1)
    cv2.putText(img, 'mode %d (%s)' % (mode, 'jump' if mode == 0 else 'fade'), (5, 15), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 255, 255), 1)
    rows.append(img)
p = os.path.join(d, 'synth_response.png'); cv2.imwrite(p, cv2.vconcat(rows)); print(p)
