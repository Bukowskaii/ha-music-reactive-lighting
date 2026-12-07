import cv2, sys, time, os, json, subprocess, threading, numpy as np
d = os.path.dirname(os.path.abspath(__file__))
SECS = 17
seq = open(os.path.join(d, 'musicseq.py')).read()
cap = cv2.VideoCapture(0, cv2.CAP_DSHOW)
cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*'MJPG'))
cap.set(cv2.CAP_PROP_FRAME_WIDTH, 3840); cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 2160)
cap.set(cv2.CAP_PROP_AUTO_EXPOSURE, 0.25); cap.set(cv2.CAP_PROP_AUTO_WB, 0); cap.set(cv2.CAP_PROP_EXPOSURE, -10)
for _ in range(30): cap.read()
e = json.load(open(os.path.join(d, 'ellipse.json')))
cx, cy, r = int(e[0]), int(e[1]), int(max(e[2], e[3]) * 0.35)
out = {}
def run():
    # MRL_RUNNER: command that runs a Python script from stdin where the device is reachable
    p = subprocess.run(os.environ.get('MRL_RUNNER', sys.executable + ' -u -').split(),
                       input=seq, capture_output=True, text=True, timeout=60)
    out['log'] = p.stdout + p.stderr
th = threading.Thread(target=run); th.start()
t0 = time.time(); cols, ts = [], []
while time.time() - t0 < SECS:
    ok, f = cap.read()
    if ok:
        cols.append(f[cy - r:cy + r, cx - r:cx + r].reshape(-1, 3).mean(0)); ts.append(time.time() - t0)
th.join(); cap.set(cv2.CAP_PROP_AUTO_EXPOSURE, 0.75); cap.release()
print(out.get('log'))
W = 1400
img = np.zeros((140, W, 3), np.uint8)
for c, t in zip(cols, ts):
    x = int(t / SECS * W); img[20:120, x:x + 4] = np.clip(c, 0, 255)
for s in range(0, SECS + 1):
    x = int(s / SECS * W); cv2.line(img, (x, 120), (x, 140), (255, 255, 255), 1)
    cv2.putText(img, str(s), (x + 2, 136), cv2.FONT_HERSHEY_SIMPLEX, 0.4, (255, 255, 255), 1)
cv2.putText(img, 'mean disc colour vs time (s, camera clock ~ pi clock)', (5, 14), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (255, 255, 255), 1)
p = os.path.join(d, 'music_test.jpg'); cv2.imwrite(p, img); print(p, len(cols), 'frames')
