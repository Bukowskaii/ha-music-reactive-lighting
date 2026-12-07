"""Turn an analysis frame and a light's settings into a colour (pure functions)."""

from __future__ import annotations

import colorsys
from dataclasses import dataclass
from typing import Any

from .const import (
    BEAT_DECAY,
    DEFAULT_OPTIONS,
    FREQUENCY_HUE_SPAN,
    MODE_FREQUENCY,
    MODE_STATIC,
    OPT_BEAT_BOOST,
    OPT_COLOR,
    OPT_CYCLE,
    OPT_MAX_BRIGHTNESS,
    OPT_MIN_BRIGHTNESS,
    OPT_MODE,
    OPT_SATURATION,
    OPT_SOURCE,
    SOURCE_BASS,
)


@dataclass(frozen=True)
class Frame:
    """One analysis frame from the client."""

    intensity: float  # 0..1
    freq: float  # 0..1, position of the spectral centre in the song's recent range
    beat: bool
    bass: float | None = None  # 0..1, low end only; None from older clients


@dataclass(frozen=True)
class Colour:
    """Hue in degrees, saturation and brightness as 0..1."""

    hue: float
    saturation: float
    brightness: float


def option(options: dict[str, Any], key: str) -> Any:
    """Read an option, falling back to the default."""
    return options.get(key, DEFAULT_OPTIONS[key])


def beat_envelope(now: float, last_beat: float | None) -> float:
    """1.0 right on a beat, fading linearly to 0 over BEAT_DECAY seconds."""
    if last_beat is None:
        return 0.0
    return max(0.0, 1.0 - (now - last_beat) / BEAT_DECAY)


def compute(options: dict[str, Any], frame: Frame, now: float, beat_env: float) -> Colour:
    """Map a frame onto a colour using one light's options."""
    mode = option(options, OPT_MODE)
    saturation = option(options, OPT_SATURATION) / 100.0
    if mode == MODE_STATIC:
        r, g, b = (max(0, min(255, int(c))) / 255.0 for c in option(options, OPT_COLOR))
        h, s, _v = colorsys.rgb_to_hsv(r, g, b)
        hue = h * 360.0
        saturation *= s
    elif mode == MODE_FREQUENCY:
        hue = frame.freq * FREQUENCY_HUE_SPAN
    else:
        cycle = max(1.0, float(option(options, OPT_CYCLE)))
        hue = (now / cycle * 360.0) % 360.0
    lo = option(options, OPT_MIN_BRIGHTNESS) / 100.0
    hi = max(lo, option(options, OPT_MAX_BRIGHTNESS) / 100.0)
    boost = option(options, OPT_BEAT_BOOST) / 100.0
    source = frame.intensity
    if option(options, OPT_SOURCE) == SOURCE_BASS and frame.bass is not None:
        source = frame.bass
    level = min(1.0, max(0.0, source) + boost * beat_env)
    return Colour(
        hue=hue % 360.0,
        saturation=saturation,
        brightness=lo + (hi - lo) * level,
    )


def tuya_music_data(colour: Colour) -> str:
    """Tuya music_data string: jump mode, H S V, white brightness and temp unused."""
    hue = round(colour.hue) % 360
    sat = round(colour.saturation * 1000)
    val = round(colour.brightness * 1000)
    return f"0{hue:04x}{sat:04x}{val:04x}{0:04x}{0:04x}"
