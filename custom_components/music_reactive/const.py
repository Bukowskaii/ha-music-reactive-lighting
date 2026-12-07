"""Constants for Music Reactive Lighting."""

from __future__ import annotations

DOMAIN = "music_reactive"

CONF_LIGHT = "light"

OPT_ENABLED = "enabled"
OPT_MODE = "mode"
OPT_CYCLE = "cycle"
OPT_MIN_BRIGHTNESS = "min_brightness"
OPT_MAX_BRIGHTNESS = "max_brightness"
OPT_SATURATION = "saturation"
OPT_BEAT_BOOST = "beat_boost"
OPT_MAX_RATE = "max_rate"
OPT_MUSIC_MODE = "music_mode"
OPT_SOURCE = "source"
OPT_COLOR = "color"
OPT_LAST_MODE = "last_mode"  # mode to return to when the Music colour control is turned off

MODE_SCROLL = "scroll"
MODE_FREQUENCY = "frequency"
MODE_STATIC = "static"
MODES = [MODE_SCROLL, MODE_FREQUENCY, MODE_STATIC]

SOURCE_WHOLE = "whole"
SOURCE_BASS = "bass"
SOURCES = [SOURCE_WHOLE, SOURCE_BASS]

DEFAULT_OPTIONS = {
    OPT_ENABLED: True,
    OPT_MODE: MODE_SCROLL,
    OPT_SOURCE: SOURCE_BASS,
    OPT_CYCLE: 60,
    OPT_COLOR: [255, 0, 128],
    OPT_MIN_BRIGHTNESS: 15,
    OPT_MAX_BRIGHTNESS: 100,
    OPT_SATURATION: 100,
    OPT_BEAT_BOOST: 0,
    OPT_MAX_RATE: 0,
    OPT_MUSIC_MODE: True,
}

# Updates per second when OPT_MAX_RATE is 0 (auto).
AUTO_RATE_MUSIC = 10
AUTO_RATE_GENERIC = 2
MAX_RATE_LIMIT = 10

# A session ends (and lights are restored) after this long without a frame.
SESSION_TIMEOUT = 5.0
# Frames above this rate are dropped.
MAX_FRAMES_PER_SECOND = 30
# Frequency mode maps the bass-to-treble range onto this much of the hue wheel.
FREQUENCY_HUE_SPAN = 280.0
# A beat's brightness boost fades out over this many seconds.
BEAT_DECAY = 0.25
