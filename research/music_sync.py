"""Desktop music -> ceiling fan light.
Captures the default output device (WASAPI loopback), detects beats/loudness,
and sends Tuya music_data strings (DP27 format) over UDP to a relay running near the device.

usage: pyw music_sync.py [--dry] [--host RELAY_HOST] [--port 7099]
"""
import argparse, socket, time, sys, warnings, numpy as np
import soundcard as sc

ap = argparse.ArgumentParser()
ap.add_argument('--dry', action='store_true', help='print instead of sending')
ap.add_argument('--host', default='127.0.0.1')
ap.add_argument('--port', type=int, default=7099)
ap.add_argument('--secs', type=float, default=0, help='stop after N seconds (0 = forever)')
ap.add_argument('--cycle', type=float, default=60, help='seconds per full trip round the colour wheel')
ap.add_argument('--floor', type=int, default=150, help='minimum brightness (0-1000) while music plays')
ap.add_argument('--punch', type=float, default=0.45, help='extra brightness on a beat (0-1)')
ap.add_argument('--via-ssh', action='store_true', help='test mode: pipe lines into relay_stdin.py (MRL_RELAY_CMD, default: run it locally)')
ap.add_argument('--log', default='', help='write "time brightness beat" lines for tuning')
ap.add_argument('--mode', type=int, default=0, help='0 = jump (crisp), 1 = fade (fan smooths)')
ap.add_argument('--style', default='d', choices=['rms', 'env', 'd'], help='rms = old, env = rms envelope, d = whole-spectrum analyser')
ap.add_argument('--color', default='scroll', choices=['scroll', 'freq'], help='scroll = slow wheel, freq = hue from spectral centre')
a = ap.parse_args()
warnings.filterwarnings('ignore', message='data discontinuity')

SR, BLOCK = 48000, 1024                 # ~21 ms per block
MIN_SEND = 0.10                         # max 10 updates/s to the fan
MIN_BEAT = 0.18                         # refractory period between beats
SILENCE_RMS, SILENCE_HOLD = 3e-3, 2.0   # stop sending after 2 s of silence
freqs = np.fft.rfftfreq(BLOCK * 2, 1 / SR)
BASS = (freqs >= 30) & (freqs < 150)
win = np.hanning(BLOCK * 2).astype(np.float32)

def music_data(h, v, mode):  # Tuya DP27: mode(0 jump/1 fade) H S V bright temp
    return '%d%04x%04x%04x%04x%04x' % (mode, int(h) % 360, 1000, int(v), 0, 0)

sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
PIPE = None
LOG = open(a.log, 'w', buffering=1) if a.log else None
if a.via_ssh:   # test path: stream lines into relay_stdin.py, locally or via MRL_RELAY_CMD (e.g. an ssh command)
    import subprocess, os
    relay = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'relay_stdin.py')
    cmd = os.environ.get('MRL_RELAY_CMD', '').split() or [sys.executable, '-u', relay]
    PIPE = subprocess.Popen(cmd, stdin=subprocess.PIPE, text=True)
def send(s):
    if a.dry: return
    if PIPE is not None:
        try: PIPE.stdin.write(s + '\n'); PIPE.stdin.flush()
        except OSError: pass
        return
    try: sock.sendto(s.encode(), (a.host, a.port))
    except OSError: pass

def run():
    buf = np.zeros(BLOCK * 2, np.float32)
    bass_avg, loud_max = 1e-6, 1e-3
    hue, last_send, last_beat, last_sound = 0.0, 0.0, 0.0, 0.0
    beats, t_stat = 0, time.time()
    env_st, env_peak = [0.0], [1e-3]
    global AN
    sys.path.insert(0, __import__('os').path.dirname(__import__('os').path.abspath(__file__)))
    from analyzer import Analyzer
    AN = Analyzer(sr=SR, hop=BLOCK)
    spk = sc.default_speaker()
    mic = sc.get_microphone(id=str(spk.name), include_loopback=True)
    print('capturing:', spk.name, flush=True)
    t_end = time.time() + a.secs if a.secs else None
    with mic.recorder(samplerate=SR, channels=2, blocksize=BLOCK) as rec:
        while not t_end or time.time() < t_end:
            x = rec.record(numframes=BLOCK).mean(axis=1).astype(np.float32)
            now = time.time()
            buf = np.roll(buf, -BLOCK); buf[-BLOCK:] = x
            rms = float(np.sqrt(np.mean(x * x)))
            if rms > SILENCE_RMS: last_sound = now
            if now - last_sound > SILENCE_HOLD:
                continue                                   # silent: leave the light alone
            spec = np.abs(np.fft.rfft(buf * win))
            bass = float(spec[BASS].mean())
            bass_avg = 0.97 * bass_avg + 0.03 * bass       # ~0.7 s running mean
            loud_max = max(rms, loud_max * 0.9995, 0.01)         # slow auto-gain
            level = min(rms / loud_max, 1.0)
            hue = (now / a.cycle * 360.0) % 360            # slow steady scroll, independent of the music
            is_beat = bass > 1.6 * bass_avg and bass > 1e-3 and now - last_beat > MIN_BEAT
            if is_beat:
                last_beat = now; beats += 1
            beat_env = a.punch * max(0.0, 1 - (now - last_beat) / 0.25)   # punch decaying over 250 ms
            if a.style == 'd':
                inten, fhue = AN.process(x)
                b = inten
                if a.color == 'freq': hue = fhue
            elif a.style == 'rms':
                b = min(1.0, 0.75 * level ** 0.7 + beat_env)
            else:
                # fast loudness envelope (instant attack, ~150 ms release) vs a slowly decaying peak
                env = rms if rms > env_st[0] else env_st[0] * 0.87 + rms * 0.13
                env_st[0] = env
                env_peak[0] = max(env, env_peak[0] * 0.9995, 0.01)   # ~10 s decay
                rel = env / env_peak[0]
                b = min(1.0, rel ** 1.6 + beat_env)
            v = a.floor + (1000 - a.floor) * b
            if is_beat or now - last_send >= MIN_SEND:
                send(music_data(hue, v, a.mode)); last_send = now
                if LOG: LOG.write('%.3f %d %d\n' % (now, int(v), int(is_beat)))
            if now - t_stat >= 1.0:
                print('rms %.4f  level %.2f  beats/s %d  hue %3d  bright %4d' % (rms, level, beats, int(hue) % 360, int(v)), flush=True)
                beats, t_stat = 0, now

def finish():
    if PIPE is not None:
        PIPE.stdin.close(); PIPE.wait(timeout=20)

while True:
    try:
        run(); finish(); break
    except KeyboardInterrupt:
        break
    except Exception as e:                                 # device changed (headset unplugged etc.): retry
        print('audio error, retrying:', e, flush=True); time.sleep(3)
