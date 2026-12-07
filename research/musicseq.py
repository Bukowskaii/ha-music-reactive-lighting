import json, time, tinytuya
import os
# Device credentials come from the environment, never from this file.
d = tinytuya.Device(os.environ['TUYA_DEVICE_ID'], os.environ['TUYA_HOST'], os.environ['TUYA_LOCAL_KEY'],
                    version=float(os.environ.get('TUYA_VERSION', '3.5')))
d.set_socketTimeout(3)
d.set_socketPersistent(True)
def md(h, v=1000, mode=0):   # tuya music_data: mode(1) H S V bright temp
    return '%d%04x%04x%04x%04x%04x' % (mode, h, 1000, v, 0, 0)
t0 = time.time()
def log(m): print('%5.2f %s' % (time.time() - t0, m), flush=True)
time.sleep(2.5)
d.set_value(21, 'music', nowait=True); log('mode music')
time.sleep(1.5)
for h, n in ((0, 'red'), (120, 'green'), (240, 'blue')):
    d.set_value(27, md(h), nowait=True); log('27 ' + n); time.sleep(2)
for i in range(50):
    d.set_value(27, md(0 if i % 2 == 0 else 240), nowait=True); time.sleep(0.1)
log('fast done')
time.sleep(1)
st = d.status().get('dps', {}); log('status 21=%s 27=%s' % (st.get('21'), st.get('27')))
d.set_multiple_values({21: 'white', 22: 1000, 23: 0}); log('restored')
