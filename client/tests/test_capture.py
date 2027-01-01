"""Capturing goes on when the output device comes and goes."""

from contextlib import contextmanager
from types import SimpleNamespace

import numpy as np
import pytest
from mrl_client import capture


class _Microphone:
    """Fails on the second block, like a device that is unplugged."""

    def __init__(self) -> None:
        self.blocks = 0

    @contextmanager
    def recorder(self, **_):
        yield self

    def record(self, numframes: int) -> np.ndarray:
        self.blocks += 1
        if self.blocks > 1:
            raise RuntimeError("device is gone")
        return np.zeros((numframes, 2))


@pytest.mark.parametrize("plugged_in", [True, False])
def test_a_device_that_was_unplugged_is_waited_for(monkeypatch, plugged_in):
    opened, errors = [], []
    recording = capture.Capture("USB", 0.003)

    def loopback(device):
        opened.append(device)
        if len(opened) == 6:
            recording.stop_event.set()
        if not plugged_in or len(opened) in (2, 3):
            raise SystemExit("No output device matches 'USB'")
        return "USB speakers", _Microphone()

    def sleep(seconds):
        errors.append(recording.latest.error)

    monkeypatch.setattr(capture, "_loopback", loopback)
    monkeypatch.setattr(capture, "time", SimpleNamespace(monotonic=lambda: 0.0, sleep=sleep))
    recording.run()
    if plugged_in:
        assert len(opened) == 6
        assert ["matches" in error for error in errors[:4]] == [False, True, True, False]
    else:  # a name that is wrong from the start is a mistake
        assert len(opened) == 1 and not errors
        assert "matches" in recording.latest.error
