# Setup guide

This walks through everything from a fresh install to lights following your music:

1. [Get your lights into Home Assistant](#1-get-your-lights-into-home-assistant) (and, for the Tuya
   fast path, the device's local key)
2. [Install the integration](#2-install-the-integration) and enrol lights
3. [Create an access token](#3-create-an-access-token-for-the-client) for the client
4. [Install and log in the client](#4-install-the-client-and-log-in)
5. [Run it](#5-run-it)

[Troubleshooting](#troubleshooting) is at the end.

## 1. Get your lights into Home Assistant

The integration drives lights that are **already in Home Assistant**. Any `light` entity works.
Which path a light uses decides how quickly it can follow the music:

| Your light | Path | Updates per second |
|---|---|---|
| Tuya light managed by [Tuya Local](https://github.com/make-all/tuya-local), whose device config has a music mode (`color_mode` with a `music` value, plus a `music_data` dp) | fast | up to 10 |
| Anything else: Hue, Zigbee, WLED, Govee, the official Tuya integration, Tuya Local devices without music mode | generic | about 2 |

You don't choose the path: the integration picks it per light. After a session starts, the
light's **Music session active** sensor shows the path in its `path` attribute (`tuya_music` or
`generic`).

### The Tuya local key (fast path only)

Tuya Local talks to the device directly on your network, so it needs the device's **local key**,
a per-device secret that Tuya's cloud assigns when the device is paired in the Tuya / Smart Life
app. Music Reactive Lighting never needs or sees this key: it reuses Tuya Local's connection.
You only need the key once, when you add the device to Tuya Local.

Ways to get it, easiest first:

1. **Tuya Local's cloud-assisted setup.** When you add the device in Tuya Local, choose the
   Smart Life login option and scan the QR code with the Smart Life app. Tuya Local fetches the
   device ID and local key for you. See
   [Tuya Local's README](https://github.com/make-all/tuya-local).
2. **tinytuya wizard.** Create a free project on the
   [Tuya IoT Platform](https://platform.tuya.com/), link your Smart Life account to it, then run
   `python -m tinytuya wizard` and give it the project's Access ID and Secret. It writes every
   device's ID and local key to `devices.json`. See the
   [tinytuya setup notes](https://github.com/jasonacox/tinytuya#setup-wizard---getting-local-keys).

Keep the local key private: anyone on your network with it can control the device. Re-pairing
the device in the app gives it a new key, and Tuya Local then needs the new one.

## 2. Install the integration

**HACS:** add `https://github.com/Bukowskaii/ha-music-reactive-lighting` as a custom repository
(category *Integration*), install **Music Reactive Lighting**, and restart Home Assistant.

**Manually:** copy `custom_components/music_reactive` into your Home Assistant
`config/custom_components/` folder and restart.

Then enrol each light:

1. **Settings → Devices & services → Add integration → Music Reactive Lighting.**
2. Pick the light. Repeat for every light you want to follow the music.
3. Optional: **Configure** on the entry changes its settings (see the main
   [README](../README.md#settings-per-light)). Changes apply immediately, even mid-song.

## 3. Create an access token for the client

The desktop client logs in to Home Assistant with a **long-lived access token**: a password-like
string tied to one HA user.

1. Log in to Home Assistant as an **administrator**. The music commands are admin-only, and the
   token gets the permissions of the user who creates it.
2. Click your name at the bottom of the sidebar to open your profile, then the **Security** tab.
3. Under **Long-lived access tokens**, choose **Create token**, name it (for example
   `mrl-client on my desktop`), and confirm.
4. **Copy the token now.** Home Assistant shows it only once.

Treat it like a password: it gives full admin access to Home Assistant. Don't paste it into
chats, issues or screenshots. To revoke it, delete it from the same Security tab; the client then
stops at its next connection, and `mrl-client login` with a new token fixes that.

Optional, tighter: create a separate admin user just for the client (**Settings → People →
Users**, with *Can only log in from the local network* turned on) and make the token as that
user, so you can revoke it without touching your own account.

## 4. Install the client and log in

You need Python 3.11 or newer on the computer that plays the music.

```
pip install "mrl-client @ git+https://github.com/Bukowskaii/ha-music-reactive-lighting#subdirectory=client"
mrl-client login http://<home-assistant-address>:8123
```

`login` asks for the token from step 3 (input is hidden), checks it against Home Assistant, and
stores it:

- in the system keyring (Windows Credential Manager, macOS Keychain, Secret Service on Linux)
  when one is available;
- otherwise in a config file only your user can read: `%APPDATA%\mrl-client\config.json` on
  Windows, `~/.config/mrl-client/config.json` elsewhere.

The token is never printed or logged. Instead of `login`, you can also set the `HA_URL` and
`HA_TOKEN` environment variables.

**Use Home Assistant's local address** (for example `http://192.168.1.10:8123` or
`http://homeassistant.local:8123`) when the computer is on the same network. A remote URL through
a reverse proxy, VPN or cloud relay works too, but every hop adds delay between the beat and the
light.

## 5. Run it

```
mrl-client run -v
```

Play something. Within a second the enrolled lights start following the music.

The lights stay under music control for as long as the client runs, including pauses between
songs and quiet moments in games: during silence they rest at their minimum brightness instead
of flipping back to normal. To hand a light back, turn its **Follow music** switch off in Home
Assistant (it is restored immediately and rejoins when you turn it back on), or stop the client
with Ctrl+C to restore every light.

Because **Follow music** is an ordinary switch, automations can decide when lights react: for
example turn it off when a game starts, or only turn it on in the evening. If you prefer lights
to go back by themselves when the music stops, use `--stop-after-silence 30` (seconds).

`-v` prints a meter once a second:

```
[########............] whole 0.40  [##################..] bass 0.91  freq 0.25  sending  20 frames/s
```

Other options:

| Option | What it does |
|---|---|
| `mrl-client devices` | List output devices that can be captured |
| `--device NAME` | Listen to a specific output (any part of its name) instead of the default |
| `--dry` | Analyse only; don't connect to Home Assistant |
| `--silence 0.003` | Audio level below which the audio counts as silent |
| `--stop-after-silence SECONDS` | Hand the lights back after this much silence (default: never, while the client runs) |
| `--fps 20` | Frames per second sent to Home Assistant (1–30) |

Audio capture by platform:

| Platform | What to do |
|---|---|
| Windows | nothing: the default output is captured through WASAPI loopback |
| Linux | nothing on PulseAudio or PipeWire: the output's monitor source is used |
| macOS | install a loopback driver such as [BlackHole](https://github.com/ExistentialAudio/BlackHole), route output through it, and pick it with `--device` |

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `Authentication failed` | The token was deleted, mistyped, or belongs to another HA instance. Create a new one and run `mrl-client login` again |
| `doesn't know the music_reactive commands yet` | Home Assistant is still starting (the client waits and retries), or the integration isn't installed or loaded: check **Settings → Devices & services** |
| `Unauthorized` / `admin required` | The token's user isn't an administrator |
| `Cannot reach Home Assistant` | Wrong URL, HA restarting, or a firewall in between. The client keeps retrying every 5 s |
| Lights flip back to normal between songs | You're running with `--stop-after-silence`; drop it, or raise the value |
| `driving none` | No light is enrolled, or every enrolled light has **Follow music** off |
| Meter stays at 0 / always `sending (quiet)` | Wrong output captured: check `mrl-client devices` and use `--device`. On macOS, set up a loopback driver |
| Light lags the music | Use HA's local address. Tuya Wi-Fi lights add 0.3 s or more on their own; lowering *Maximum updates per second* can help on a weak signal |
| Light flashes but doesn't feel in time | Set **Brightness follows** to *Bass* (the default for new lights) |
| A Tuya light uses `generic` | Its Tuya Local device config has no music mode, or *Use the light's music mode* is off in the light's settings |
| Windows: `mrl-client.exe` "Permission denied" or blocked | Some security policies block unsigned launchers. Run `python -m mrl_client` instead |
