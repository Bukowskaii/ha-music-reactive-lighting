from custom_components.music_reactive.colour import (
    Colour,
    Frame,
    beat_envelope,
    compute,
    tuya_music_data,
)
from custom_components.music_reactive.const import DEFAULT_OPTIONS


def test_scroll_hue_follows_time_and_brightness_spans_range():
    opts = {**DEFAULT_OPTIONS, "cycle": 60, "min_brightness": 20, "max_brightness": 80}
    c = compute(opts, Frame(intensity=0.5, freq=0.9, beat=False), now=15.0, beat_env=0)
    assert c.hue == 90.0
    assert abs(c.brightness - 0.5) < 1e-9
    assert compute(opts, Frame(0.0, 0, False), 0, 0).brightness == 0.2
    assert abs(compute(opts, Frame(1.0, 0, False), 0, 0).brightness - 0.8) < 1e-9


def test_frequency_mode_and_beat_boost():
    opts = {**DEFAULT_OPTIONS, "mode": "frequency", "beat_boost": 50, "min_brightness": 0}
    c = compute(opts, Frame(intensity=0.2, freq=0.5, beat=True), now=0, beat_env=1.0)
    assert c.hue == 140.0
    assert abs(c.brightness - 0.7) < 1e-9


def test_static_mode_uses_picked_colour():
    opts = {**DEFAULT_OPTIONS, "mode": "static", "color": [0, 0, 255], "saturation": 50}
    c = compute(opts, Frame(intensity=1.0, freq=0.9, beat=False), now=123.0, beat_env=0)
    assert c.hue == 240.0
    assert c.saturation == 0.5
    white = compute({**opts, "color": [255, 255, 255]}, Frame(1.0, 0, False), 0, 0)
    assert white.saturation == 0.0


def test_beat_envelope_decays():
    assert beat_envelope(1.0, None) == 0.0
    assert beat_envelope(1.0, 1.0) == 1.0
    assert beat_envelope(1.5, 1.0) == 0.0


def test_tuya_music_data_format():
    s = tuya_music_data(Colour(hue=359.6, saturation=1.0, brightness=0.15))
    assert s == "0" + "0000" + "03e8" + "0096" + "0000" + "0000"
    assert len(s) == 21


def test_bass_source_uses_low_end_and_falls_back_for_old_clients():
    opts = {**DEFAULT_OPTIONS, "source": "bass", "min_brightness": 0}
    assert compute(opts, Frame(0.2, 0, False, bass=0.9), 0, 0).brightness == 0.9
    assert compute(opts, Frame(0.2, 0, False), 0, 0).brightness == 0.2
