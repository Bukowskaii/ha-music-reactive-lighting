"""Constants for Music Reactive Lighting."""

from __future__ import annotations

DOMAIN = "music_reactive"

CONF_LIGHT = "light"
# The unique id of the one entry without a light, which holds the settings for all of them.
GENERAL = "general"

OPT_ENABLED = "enabled"
OPT_MODE = "mode"
OPT_CYCLE = "cycle"
OPT_MIN_BRIGHTNESS = "min_brightness"
OPT_MAX_BRIGHTNESS = "max_brightness"
OPT_SATURATION = "saturation"
OPT_BEAT_BOOST = "beat_boost"
OPT_MAX_RATE = "max_rate"
OPT_SOURCE = "source"
OPT_COLOR = "color"
OPT_DELAY = "delay"
# In the general entry only:
OPT_KNOWN_SONGS = "known_songs"
OPT_SAVE_UNTITLED = "save_untitled"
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
    OPT_DELAY: 200,
}
DEFAULT_GENERAL_OPTIONS = {OPT_KNOWN_SONGS: True, OPT_SAVE_UNTITLED: False}

# Updates per second when OPT_MAX_RATE is 0 (auto).
AUTO_RATE_GENERIC = 5
MAX_RATE_LIMIT = 10

# A light's delay, in ms. Frames can come early by the longest of these, so that every light can get
# its commands ahead of the music by its own delay.
MAX_DELAY = 500
DELAY_STEP = 10

# Calibrating a light: the client plays a click and the light flashes with it. It stops this long after
# the start or the last change of a setting (seconds)...
CALIBRATION_TIME = 60.0
# ...and this is how long the client gets to play its first click and hear it.
CALIBRATION_ANSWER = 8.0
# How dark the light goes between two flashes (%).
CALIBRATION_MIN_BRIGHTNESS = 10

# A session ends (and lights are restored) after this long without a frame.
SESSION_TIMEOUT = 5.0
# Frames above this rate are dropped.
MAX_FRAMES_PER_SECOND = 30
# Frequency mode maps the bass-to-treble range onto this much of the hue wheel.
FREQUENCY_HUE_SPAN = 280.0
# A beat's brightness boost fades out over this many seconds.
BEAT_DECAY = 0.25
