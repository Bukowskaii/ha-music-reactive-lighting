import numpy as np
from mrl_client.analyzer import Analyzer
from mrl_client.ha import websocket_url

SR, HOP = 48000, 1024


def _blocks(signal):
    for k in range(0, len(signal) - HOP + 1, HOP):
        yield signal[k : k + HOP].astype(np.float32)


def test_kicks_give_beats_and_bright_hits():
    t = np.arange(SR * 8) / SR
    sig = 0.01 * np.random.default_rng(0).standard_normal(len(t))
    for start in np.arange(0, 8, 0.5):  # 120 bpm kick
        idx = (t >= start) & (t < start + 0.12)
        sig[idx] += 0.6 * np.sin(2 * np.pi * 60 * (t[idx] - start)) * np.exp(-(t[idx] - start) * 30)
    an = Analyzer(sr=SR, hop=HOP)
    feats = [an.process(b) for b in _blocks(sig)]
    beats = sum(f.beat for f in feats[200:])  # after warm-up
    assert 6 <= beats <= 12  # ~8 kicks in the last ~3.7 s
    peak = max(f.intensity for f in feats[200:])
    trough = min(f.intensity for f in feats[200:])
    assert peak > 0.6 and trough < 0.3
    assert all(0 <= f.freq <= 1 for f in feats)
    # bass-only intensity pulses with the kick: high right after it, low before the next
    tail = feats[200:]
    assert max(f.bass for f in tail) > 0.8
    assert min(f.bass for f in tail) < 0.1


def test_websocket_url():
    assert websocket_url("http://ha.local:8123") == "ws://ha.local:8123/api/websocket"
    assert websocket_url("https://ha.example.com/") == "wss://ha.example.com/api/websocket"
