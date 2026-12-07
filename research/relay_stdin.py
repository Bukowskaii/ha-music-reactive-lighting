import json, sys, time, tinytuya
import os
# Device credentials come from the environment, never from this file.
d = tinytuya.Device(os.environ['TUYA_DEVICE_ID'], os.environ['TUYA_HOST'], os.environ['TUYA_LOCAL_KEY'],
                    version=float(os.environ.get('TUYA_VERSION', '3.5')))
d.set_socketTimeout(2); d.set_socketPersistent(True)
d.set_value(21, 'music', nowait=True)
n, last = 0, 0.0
for line in sys.stdin:
    s = line.strip()
    if len(s) != 21: continue
    now = time.time()
    if now - last < 0.09: continue          # cap ~10/s
    try:
        d.set_value(27, s, nowait=True); n += 1; last = now
    except Exception as ex:
        print('send err', ex, flush=True); time.sleep(0.5)
d.set_multiple_values({21: 'white', 22: 1000, 23: 0})
print('relay done, forwarded', n, flush=True)
