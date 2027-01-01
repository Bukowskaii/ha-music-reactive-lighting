<div align="center">

# Music Reactive Lighting for Home Assistant

**Make Home Assistant lights react to the music playing on your computer, locally, with no cloud.**

[![Ko-Fi](https://img.shields.io/badge/Ko--fi-F16061?style=for-the-badge&logo=ko-fi&logoColor=white)](https://ko-fi.com/bukowskaii)
[![Tests](https://img.shields.io/github/actions/workflow/status/Bukowskaii/ha-music-reactive-lighting/tests.yml?branch=main&style=for-the-badge&logo=github&label=Tests)](https://github.com/Bukowskaii/ha-music-reactive-lighting/actions/workflows/tests.yml)
[![Release](https://img.shields.io/github/v/release/Bukowskaii/ha-music-reactive-lighting?style=for-the-badge&logo=github&label=Release)](https://github.com/Bukowskaii/ha-music-reactive-lighting/releases/latest)
[![HACS](https://img.shields.io/badge/HACS-Default-41BDF5?style=for-the-badge&logo=homeassistantcommunitystore&logoColor=white)](#1-the-integration)
[![License](https://img.shields.io/badge/License-MIT-blue.svg?style=for-the-badge)](LICENSE)

</div>

A small client on your desktop listens to system audio and boils it down to an intensity and
colour about 20 times a second. A Home Assistant custom integration turns those frames into light
commands, up to 5 per second by default. It works with any light in Home Assistant that can dim; colour
lights also change colour.

> Status: **0.2.1, early.** Tested on IKEA lights over Matter, a Hue bulb over Zigbee (ZHA), a Tuya
> ceiling fan's light and HA's test harness.
> See [PLAN.md](PLAN.md) for the design.

```
desktop audio → mrl-client (analysis) → HA websocket API → integration → your lights
```

## Install

**Full walkthrough: [docs/setup.md](docs/setup.md)**, including how to create the access token
and troubleshooting. The short version:

### 1. The integration

In Home Assistant, open **Settings → Marketplace**, search for **Music Reactive Lighting** and select
**Install**, or go straight there:

[![Open Music Reactive Lighting in the Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=Bukowskaii&repository=ha-music-reactive-lighting&category=integration)

Restart Home Assistant if it asks you to. On Home Assistant 2026.10 or older, search for it in
[HACS](https://www.hacs.xyz/docs/use/) instead, download it and restart. Or copy
`custom_components/music_reactive` into your `config/custom_components/` and restart.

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

Music never turns a light on. A light that is off joins a few seconds after you turn it on. One you turn
off in Home Assistant while the music plays stays off, but may still have the music's colour the next
time it comes on ([wall switches and remotes](docs/setup.md#5-run-it) can be slower to register). A group
counts as on while any of its lights is on, and then the music lights all of them.

| Platform | Audio capture |
|---|---|
| Windows | works out of the box (WASAPI loopback of the default output) |
| Linux | PulseAudio / PipeWire monitor source |
| macOS | needs a loopback driver such as BlackHole |

`mrl-client devices` lists outputs; `mrl-client run --device "Speakers"` picks one.
`mrl-client run --dry` shows the analysis without touching Home Assistant.

### Songs it has heard before

Every light takes a moment to react, so lights that follow the music live are always a little late. Home
Assistant therefore saves the levels of each song it gets. When the song plays again, it recognises it by
its sound within a second or two, and the lights get their commands early. The first time a song plays, the
lights follow it live.

**Tune each light:** turn the light on, pause the music and switch on **Calibrate** on its device page. Your
computer plays a steady click and the light flashes with it. Move **Light delay** until the two happen
together: raise it if the flash comes after the click, lower it if it comes before. Slow speakers, such
as Bluetooth ones, are taken into account that way too.

#### What is saved, and where

- **Per song:** its title and artist, the levels of every 21 ms of sound, and a fingerprint of every other
  one. No audio, and it can't be turned back into sound. A song takes about 35 KB.
- **Where:** in `.cache/music_reactive` in Home Assistant's configuration folder. Home Assistant leaves
  `.cache` out of its own backups.
- **How much:** about 1,000 songs (55 hours, 35 MB). After that, the songs that were unused the longest go
  first. Nothing is saved while less than 300 MB is free.
- **Easy on an SD card:** a known song is read once when it starts (each version of it, if there are more),
  and a new one is written once when it ends. Playing known songs writes nothing, unless a part was still
  missing. Only after a session is it noted when they were last played.
- **Only sound with a title:** the client asks Windows what your player shows, so calls and games are left
  out. A video in a browser usually has a title too. On Linux and macOS the client can't read titles yet:
  turn on **Also save sound without a title** there. Everything you hear for 30 seconds or longer is then
  saved, including calls, and someone with the files could check whether a particular recording was played.
- **Songs you skip:** the part you heard is saved if it is 30 seconds or longer. At the next play the lights
  are early up to there and live from there on, and the missing part is added to the song.
- **For any light:** the music is saved, not what your lights did. Lights you add later can use all of it.

#### See, export, delete or turn it off

Under **Settings → Devices & services → Music Reactive Lighting → General settings → Configure**:

- **Saved songs** lists them. Tick the ones to delete.
- **Export songs** makes a file with all songs, or the ones you tick: as a backup, for another Home
  Assistant, or for a friend. The download link works for 10 minutes, for anyone who has it. The file shows
  its reader the titles you listened to.
- **Import songs** reads such a file. Songs you already have are skipped and none of yours are replaced.
- **Delete all saved songs** clears everything.
- **Settings for all lights** has **Send known songs early**. When it is off, nothing is saved and the lights
  always follow live.

To keep one computer out of it, start its client with `--live`. It then sends neither fingerprints nor titles.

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
| Maximum updates per second | 0 (auto) | Auto = 5; you can set 1 to 10. A light only gets an update when the music has changed enough to see, or after a second without one if the light is free, so a beat rarely has to wait for a turn. A light that can't be updated about three times a second follows the average loudness instead of single beats. Updates slow down by themselves when commands take long or fail, or the light drops offline |
| Light delay | 200 ms | How early this light gets its commands when the song is known (0 to 500 ms) |
| Enabled | on | Whether this light takes part |

Each enrolled light also gets entities you can put on a dashboard or use in automations:
**Music colour** (a light-style control with a colour wheel: picking a colour switches to static
mode; on = static mode, off = back to the previous mode; its brightness slider sets the maximum
brightness),
**Follow music** (switch), **Colour mode** and **Brightness follows** (selects), **Light delay** (slider),
**Calibrate** (switch; turns itself off after a minute),
and **Music session active** (binary sensor;
its `max_updates_per_second` attribute is the maximum you set, not the slower rate a struggling light gets).

## Security

- The client talks only to Home Assistant's own websocket API; no new port is opened.
- It sends levels, fingerprints of the sound and the title of the song, never audio.
- Commands require an administrator token, and only lights you enrolled can be driven.
- Lights are driven only through Home Assistant's own `light.turn_on` and `light.turn_off` actions; the
  integration never sees device keys.

## Development

```
ruff check . && ruff format --check .
pytest tests                          # integration: needs pytest-homeassistant-custom-component
                                      # (Linux/macOS; use Docker on Windows)
pytest -p no:homeassistant client/tests   # client
```

## License

MIT, see [LICENSE](LICENSE).
