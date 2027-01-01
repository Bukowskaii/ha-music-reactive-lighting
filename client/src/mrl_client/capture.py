"""System-audio capture (loopback of an output device) on a background thread."""

from __future__ import annotations

import sys
import threading
import time
import warnings
from collections.abc import Callable
from dataclasses import dataclass, field

import numpy as np

from .analyzer import Analyzer, Features

SAMPLE_RATE = 48000
BLOCK = 1024  # ~21 ms


def _soundcard():
    """The sound library. It is loaded when needed, because that fails without a sound system."""
    import soundcard

    # Windows capture occasionally drops a few samples; harmless for the analysis. The library turns these
    # warnings on when it is loaded, so they can only be turned off after that.
    warnings.filterwarnings("ignore", message="data discontinuity")
    return soundcard


def list_outputs() -> list[str]:
    return [s.name for s in _soundcard().all_speakers()]


def _speaker(device: str | None):
    sc = _soundcard()
    if not device:
        return sc.default_speaker()
    matches = [s for s in sc.all_speakers() if device.lower() in s.name.lower()]
    if not matches:
        raise SystemExit(f"No output device matches {device!r}; see `mrl-client devices`")
    return matches[0]


def output(device: str | None):
    """The speaker to play something on so that it is heard and `device` captures it."""
    # On macOS the captured device is a loopback driver, which makes no sound itself.
    return _speaker(None if sys.platform == "darwin" else device)


def _loopback(device: str | None):
    speaker = _speaker(device)
    return speaker.name, _soundcard().get_microphone(id=str(speaker.name), include_loopback=True)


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
    def __init__(
        self,
        device: str | None,
        silence_rms: float,
        heard: Callable[[float, np.ndarray, Features], None] | None = None,
    ) -> None:
        """`heard` gets every block, when it was captured and its features. It must return at once."""
        super().__init__(daemon=True, name="mrl-capture")
        self.heard = heard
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
                        if self.heard is not None:
                            self.heard(now, x, features)
            except SystemExit as e:  # no such device...
                self.latest.error = str(e)
                if not self.latest.device:
                    return
                time.sleep(3)  # ...any more: it may be plugged in again
            except Exception as e:
                self.latest.error = f"audio error, retrying: {e}"
                time.sleep(3)
