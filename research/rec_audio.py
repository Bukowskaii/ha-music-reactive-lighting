import sys, warnings, numpy as np, soundcard as sc
warnings.filterwarnings('ignore', message='data discontinuity')
out, secs = sys.argv[1], float(sys.argv[2])
spk = sc.default_speaker()
mic = sc.get_microphone(id=str(spk.name), include_loopback=True)
with mic.recorder(samplerate=48000, channels=2) as r:
    x = r.record(numframes=int(48000 * secs))
np.save(out, x.mean(axis=1).astype(np.float32))
print('saved', out, 'rms %.4f' % float(np.sqrt((x ** 2).mean())))
