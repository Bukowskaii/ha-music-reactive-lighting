import json, time, tinytuya
import os
# Device credentials come from the environment, never from this file.
d = tinytuya.Device(os.environ['TUYA_DEVICE_ID'], os.environ['TUYA_HOST'], os.environ['TUYA_LOCAL_KEY'],
                    version=float(os.environ.get('TUYA_VERSION', '3.5')))
d.set_socketTimeout(2); d.set_socketPersistent(True)
def md(v, mode, h=0): return '%d%04x%04x%04x%04x%04x' % (mode, h, 1000, int(v), 0, 0)
d.set_value(21, 'music', nowait=True); time.sleep(1.5)
T0 = time.time()
def mark(m): print('%.3f %s' % (time.time(), m), flush=True)
def hold(v, mode, secs):
    end = time.time() + secs
    while time.time() < end:
        d.set_value(27, md(v, mode), nowait=True); time.sleep(0.1)
def square(hz, mode, secs, lo=150, hi=1000):
    end = time.time() + secs; half = 0.5 / hz; st = True
    while time.time() < end:
        d.set_value(27, md(hi if st else lo, mode), nowait=True); st = not st; time.sleep(half)
for mode in (0, 1):
    mark('mode%d steady' % mode); hold(1000, mode, 2); hold(150, mode, 2)
    mark('mode%d ramp' % mode)
    for v in range(0, 1001, 100): hold(v, mode, 0.5)
    for hz in (1, 2, 4, 8):
        mark('mode%d sq%dHz' % (mode, hz)); square(hz, mode, 3)
mark('end')
d.set_multiple_values({21: 'white', 22: 1000, 23: 0})
