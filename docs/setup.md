# Setup guide

This walks through everything from a fresh install to lights following your music:

1. [Get your lights into Home Assistant](#1-get-your-lights-into-home-assistant)
2. [Install the integration](#2-install-the-integration) and enrol lights
3. [Create an access token](#3-create-an-access-token-for-the-client) for the client
4. [Install and log in the client](#4-install-the-client-and-log-in)
5. [Run it](#5-run-it)

[Songs it has heard before](#songs-it-has-heard-before), [Upgrading](#upgrading-from-02) and
[Troubleshooting](#troubleshooting) are at the end.

## 1. Get your lights into Home Assistant

The integration drives lights that are **already in Home Assistant**. Any `light` entity that can dim
works. Lights without colour follow the music with their brightness only.
Each one is driven through Home Assistant's ordinary light actions, up to 5 times a second by default.
You can change that with **Maximum updates per second** in its settings (1 to 10).

If commands start to take long or fail, or the light drops offline, updates slow down by themselves so
they don't pile up. Some integrations (Tuya Local, for example) report a command as done before the light
has acted on it, so a light that merely lags can't be noticed: lower the setting for that light.

## 2. Install the integration

**Marketplace** (Home Assistant 2026.11 or newer): open **Settings → Marketplace**, search for
**Music Reactive Lighting** and select **Install**, or [go straight to it](https://my.home-assistant.io/redirect/marketplace_repository/?owner=Bukowskaii&repository=ha-music-reactive-lighting&category=integration).
Restart Home Assistant if it asks you to.

**HACS** (Home Assistant 2026.10 or older): search for **Music Reactive Lighting** in HACS, download it,
and restart Home Assistant.

**Manually:** copy `custom_components/music_reactive` into your Home Assistant
`config/custom_components/` folder and restart.

Then enrol each light:

1. **Settings → Devices & services → Add integration → Music Reactive Lighting.**
2. Pick the light. Repeat for every light you want to follow the music.
3. Optional: **Configure** on the entry changes its settings (see the main
   [README](../README.md#settings-per-light)). Changes apply immediately, even mid-song.

The integration also adds an entry called **General settings**, with the setting that applies to all lights.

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
with Ctrl+C to restore every light that is on.

Lights that are off stay off: they join a few seconds after you turn them on. If you turn a light off
in Home Assistant while the music plays, it stays off. For a few seconds, the integration checks that it
does and turns it off again if it comes back on, also if that was you at a wall switch. With a wall switch, remote or another app, a
light that reports slowly can come back on, because the next update may go out before Home Assistant
knows; turn it off in Home Assistant instead. After you turn a light off during the music, it may
still have the music's colour the next time it comes on.

For up to a minute after the music ends, the integration checks that each light really went back, and
sends its earlier look again if not. A change made with a wall dimmer, remote or another app in the first
seconds can be undone by that, because it looks the same as a light that missed the message.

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
| `--live` | Don't send fingerprints and titles: nothing is saved, and the lights always follow live |
| `--silence 0.003` | Audio level below which the audio counts as silent |
| `--stop-after-silence SECONDS` | Hand the lights back after this much silence (default: never, while the client runs) |
| `--fps 20` | Frames per second sent to Home Assistant (1–30) |

Audio capture by platform:

| Platform | What to do |
|---|---|
| Windows | nothing: the default output is captured through WASAPI loopback |
| Linux | nothing on PulseAudio or PipeWire: the output's monitor source is used |
| macOS | install a loopback driver such as [BlackHole](https://github.com/ExistentialAudio/BlackHole), route output through it, and pick it with `--device` |

## Songs it has heard before

The first time a song plays, the lights follow it live, and Home Assistant saves its levels. When the song
plays again, at any volume, it is recognised within a second or two and the lights get their commands early.
The client's meter then shows `sending, early (known song)`. If you skip to another song, the lights follow
the old one for about half a second more.

### Calibrate each light

Every light and every speaker is a bit different, so set each light's delay once:

1. Start the client, turn the light on and pause the music.
2. Open the light's device page (**Settings → Devices & services → Music Reactive Lighting**) and switch on
   **Calibrate**. Your computer plays a steady click and the light flashes with it. The other lights go back
   to normal meanwhile.
3. Move **Light delay** until the flash and the click happen together. If the flash comes **after** the
   click, raise it; if it comes **before** the click, lower it.

**Calibrate** switches itself off a minute after your last change, or you can switch it off yourself. Do it again if you
switch to other speakers, above all Bluetooth ones.

You can also move the slider while a known song plays. 200 ms, the default, suits many
lights. The slider makes no difference while a song plays for the first time.

### See, export or delete what is saved

Open **Settings → Devices & services → Music Reactive Lighting → General settings → Configure**:

- **Saved songs**: all of them with title, artist and length. Tick the ones to delete.
- **Export songs**: tick the ones you want, or none for all, and download the file within 10 minutes.
- **Import songs**: choose a file made with **Export songs**, here or on another Home Assistant. Afterwards it says
  how many songs were new, and how many you already had.
- **Delete all saved songs**
- **Settings for all lights**: turn **Send known songs early** off to save nothing and always follow live, or
  turn **Also save sound without a title** on.

Songs are saved in `.cache/music_reactive` in Home Assistant's configuration folder: title, artist, levels and
fingerprints, no audio. Home Assistant's backups leave that folder out, so export the songs if you want to keep
them when you move to another machine. Deleting the **General settings** entry deletes the songs too. The main
[README](../README.md#what-is-saved-and-where) has the details.

The title comes from your media player, through Windows. **On Linux and macOS** the client can't read it yet, so
nothing is saved there until you turn on **Also save sound without a title**.

## Upgrading from 0.2

Update both the integration and the client. If only one of them is new, the lights just keep following live.

To go back to 0.2 later, delete the **General settings** entry first: 0.2 doesn't know it, and the client
can't start while it is there. That deletes the saved songs too. To keep them for later, use **Export songs**
before, and import the file when you have 0.3 again.

## Upgrading from 0.1.0

Your lights and settings are kept, but three things change:

- **More updates:** lights on automatic now get up to 5 updates a second instead of 2. To go back, set
  **Maximum updates per second** to 2.
- **Tuya lights** no longer use their music mode. They follow the music through Home Assistant's ordinary
  light actions like every other light, and the setting *Use the light's music mode when available* is
  gone.
- **Lights that are off stay off.** 0.1.0 turned them on for the music.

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
| Light lags the music | Use HA's local address. Wi-Fi lights can add 0.3 s or more on their own; lowering *Maximum updates per second* can help on a weak signal |
| A song isn't in the list of saved songs | It has to play for 30 seconds, with its title shown by your player. A song is saved when it ends. Home Assistant's log says so if the disk is too full |
| Light is out of time only with songs you played before | [Calibrate it](#calibrate-each-light) |
| **Calibrate** says the client isn't sending music | Start `mrl-client run`. With `--stop-after-silence`, play something first |
| The light sometimes stays lit or skips a flash while calibrating | The light, or its connection, can't keep up. Judge by the flashes that do look steady. If it keeps happening, lower *Maximum updates per second* |
| **Calibrate** says the client can't play or hear the click | The client's window has the reason. After changing the output device, restart the client. On macOS, the default output must also feed the loopback driver (a multi-output device) |
| Light flashes but doesn't feel in time | Set **Brightness follows** to *Bass* (the default for new lights) |
| Windows: `mrl-client.exe` "Permission denied" or blocked | Some security policies block unsigned launchers. Run `python -m mrl_client` instead |
