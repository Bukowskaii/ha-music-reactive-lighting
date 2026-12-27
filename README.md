<div align="center">

# Music Reactive Lighting for Home Assistant

**Make Home Assistant lights react to the music playing on your computer, locally, with no cloud.**

[![Ko-Fi](https://img.shields.io/badge/Ko--fi-F16061?style=for-the-badge&logo=ko-fi&logoColor=white)](https://ko-fi.com/bukowskaii)
[![Tests](https://img.shields.io/github/actions/workflow/status/Bukowskaii/ha-music-reactive-lighting/tests.yml?branch=main&style=for-the-badge&logo=github&label=Tests)](https://github.com/Bukowskaii/ha-music-reactive-lighting/actions/workflows/tests.yml)
[![Release](https://img.shields.io/github/v/release/Bukowskaii/ha-music-reactive-lighting?style=for-the-badge&logo=github&label=Release)](https://github.com/Bukowskaii/ha-music-reactive-lighting/releases/latest)
[![HACS](https://img.shields.io/badge/HACS-Custom-41BDF5?style=for-the-badge&logo=homeassistantcommunitystore&logoColor=white)](#1-the-integration)
[![License](https://img.shields.io/badge/License-MIT-blue.svg?style=for-the-badge)](LICENSE)

</div>

A small client on your desktop listens to system audio and boils it down to an intensity and
colour about 20 times a second. A Home Assistant custom integration turns those frames into light
commands. Tuya lights with a music mode (managed by [Tuya Local](https://github.com/make-all/tuya-local))
get a fast path of up to 10 updates per second; any other HA light works through a slower fallback
of about 2 per second.

> Status: **0.1.0, early.** Tested against a Tuya RGB ceiling-fan light and HA's test harness.
> See [PLAN.md](PLAN.md) for the design.

```
desktop audio → mrl-client (analysis) → HA websocket API → integration → your lights
```

## Install

**Full walkthrough: [docs/setup.md](docs/setup.md)**, including how to create the access token,
how to get a Tuya device's local key for Tuya Local, and troubleshooting. The short version:

### 1. The integration

Until it's in the default catalog, add this repository as a custom repository in HACS
(category *Integration*), install **Music Reactive Lighting** and restart Home Assistant.
Or copy `custom_components/music_reactive` into your `config/custom_components/`.

Then **Settings → Devices & services → Add integration → Music Reactive Lighting** and pick a
light. Add it once per light you want to follow the music.

### 2. The client

Python 3.11 or newer:

```
pip install "mrl-client @ git+https://github.com/Bukowskaii/ha-music-reactive-lighting#subdirectory=client"
mrl-client login http://homeassistant.local:8123
mrl-client run -v
```

`login` asks for a **long-lived access token**: in Home Assistant open your profile (your name at
the bottom of the sidebar) → **Security** → **Long-lived access tokens** → **Create token**, and
copy it (it is shown only once). The token must belong to an **administrator**. It is stored in
your system keyring, or in a config file readable only by you if there is no keyring. Use Home
Assistant's local address for the lowest delay.

Play some music and the lights follow it within a second. While the client runs, the lights stay
in music mode through pauses between songs (they rest at their minimum brightness). They go back
to exactly how they were when you turn a light's **Follow music** switch off, stop the client, or
if it disconnects.

| Platform | Audio capture |
|---|---|
| Windows | works out of the box (WASAPI loopback of the default output) |
| Linux | PulseAudio / PipeWire monitor source |
| macOS | needs a loopback driver such as BlackHole |

`mrl-client devices` lists outputs; `mrl-client run --device "Speakers"` picks one.
`mrl-client run --dry` shows the analysis without touching Home Assistant.

## Settings (per light)

Open the light's entry under **Devices & services → Music Reactive Lighting → Configure**.

| Setting | Default | What it does |
|---|---|---|
| Brightness follows | Bass | **Bass**: pulses with the kick drum and bass line. **Whole mix**: follows everything (vocals, synths, drums) |
| Colour mode | Scroll | **Scroll**: colour moves slowly round the wheel. **Frequency**: colour follows the music, bass red → treble violet. **Static**: one colour you pick, only brightness moves |
| Static colour | pink | Used in static mode; also settable with the colour wheel of the **Music colour** control |
| Scroll period | 60 s | One trip round the wheel in scroll mode |
| Minimum / maximum brightness | 15 % / 100 % | Brightness range used while music plays |
| Saturation | 100 % | Lower for pastel colours |
| Beat boost | 0 % | Extra flash on each detected beat (the analysis already follows hits) |
| Maximum updates per second | 0 (auto) | Auto = 10 on the Tuya fast path, 2 otherwise |
| Use the light's music mode | on | Turn off to drive a Tuya light with ordinary light commands |
| Enabled | on | Whether this light takes part |

Each enrolled light also gets entities you can put on a dashboard or use in automations:
**Music colour** (a light-style control with a colour wheel: picking a colour switches to static
mode; on = static mode, off = back to the previous mode; its brightness slider sets the maximum
brightness),
**Follow music** (switch), **Colour mode** and **Brightness follows** (selects), and **Music session active** (binary sensor,
with the path in use as an attribute).

## Security

- The client talks only to Home Assistant's own websocket API; no new port is opened.
- Commands require an administrator token, and only lights you enrolled can be driven.
- Device keys never leave Home Assistant: the Tuya fast path reuses Tuya Local's connection.

## Development

```
ruff check . && ruff format --check .
pytest tests                          # integration: needs pytest-homeassistant-custom-component
                                      # (Linux/macOS; use Docker on Windows)
pytest -p no:homeassistant client/tests   # client
```

## License

MIT, see [LICENSE](LICENSE).
