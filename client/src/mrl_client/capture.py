"""System-audio capture (loopback of an output device) on a background thread."""

from __future__ import annotations

import threading
import time
import warnings
from dataclasses import dataclass, field

import numpy as np

from .analyzer import Analyzer, Features

# Windows capture occasionally drops a few samples; harmless for the analysis. Set at import
# (main thread): a filter set inside the capture thread doesn't apply on Python 3.14.
warnings.filterwarnings("ignore", message="data discontinuity")

SAMPLE_RATE = 48000
BLOCK = 1024  # ~21 ms


def list_outputs() -> list[str]:
    import soundcard as sc

    return [s.name for s in sc.all_speakers()]


def _loopback(device: str | None):
    import soundcard as sc

    if device:
        matches = [s for s in sc.all_speakers() if device.lower() in s.name.lower()]
        if not matches:
            raise SystemExit(f"No output device matches {device!r}; see `mrl-client devices`")
        speaker = matches[0]
    else:
        speaker = sc.default_speaker()
    return speaker.name, sc.get_microphone(id=str(speaker.name), include_loopback=True)


@dataclass
class Latest:
    """What the capture thread has seen since the sender last looked."""

    lock: threading.Lock = field(default_factory=threading.Lock)
    features: Features | None = None
    beat: bool = False
    rms: float = 0.0
    last_sound: float = 0.0
    device: str = ""
    error: str = ""

    def take(self) -> tuple[Features | None, bool]:
        with self.lock:
            features, beat = self.features, self.beat
            self.beat = False
            return features, beat


class Capture(threading.Thread):
    def __init__(self, device: str | None, silence_rms: float) -> None:
        super().__init__(daemon=True, name="mrl-capture")
        self.device = device
        self.silence_rms = silence_rms
        self.latest = Latest()
        self.stop_event = threading.Event()

    def run(self) -> None:
        analyzer = Analyzer(sr=SAMPLE_RATE, hop=BLOCK)
        while not self.stop_event.is_set():
            try:
                name, mic = _loopback(self.device)
                self.latest.device = name
                with mic.recorder(samplerate=SAMPLE_RATE, channels=2, blocksize=BLOCK) as rec:
                    while not self.stop_event.is_set():
                        x = rec.record(numframes=BLOCK).mean(axis=1).astype(np.float32)
                        rms = float(np.sqrt(np.mean(x * x)))
                        features = analyzer.process(x)
                        now = time.monotonic()
                        with self.latest.lock:
                            self.latest.features = features
                            self.latest.beat = self.latest.beat or features.beat
                            self.latest.rms = rms
                            if rms > self.silence_rms:
                                self.latest.last_sound = now
                            self.latest.error = ""
            except SystemExit as e:
                self.latest.error = str(e)
                return
            except Exception as e:
                self.latest.error = f"audio error, retrying: {e}"
                time.sleep(3)
