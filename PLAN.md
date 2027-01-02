# ha-music-reactive-lighting — design

Status: **0.3.0** (2027-01-01). The Tuya fast path shipped in 0.1.0 and was removed in 0.2.0 after the
HACS review (§13). Phases 1, 3, 4 and 5 are implemented; phase 6 is open.

## 1. Why this exists

My office ceiling fan (Amico 52" RGB flush mount, a Tuya fan-light) has a "music" mode, but
the only thing that can drive it is the Tuya/Smart Life phone app listening through the
**phone's microphone**. Music in the office plays on the desktop, and nothing on the market
connects desktop audio to this light:

- Spotify's beat-level Audio Analysis API was closed to new apps on 2024-11-27.
- LedFx, SignalRGB and OpenRGB don't speak Tuya; Hue Sync and Govee only drive their own brands.
- Home Assistant light commands reach the fan at up to 10/s, but it fades between them, which smears
  beats (camera test, 2026-12-29).

Measured on 2026-12-06: the fan accepts Tuya `music_data` (DP 27) **locally**, follows it in
"jump" mode at up to **8 changes/s**, with about **0.3 s** end-to-end delay, most of it the fan's Wi-Fi.

**Core principle:** the analysis happens where the music plays (the desktop); Home Assistant
owns the lights. **No cloud, no new network port, no device keys outside HA.**

## 2. Requirements (locked)

1. **Distributed through the Home Assistant Marketplace** (built into HA since 2026.11; HACS-based
   catalog) as a community integration. It must work on every install type, including HA Container.
2. **Lights:** any HA `light` entity, driven only through HA's public light actions
   (`light.turn_on`), at up to 5 updates/s by default; the user can set 1–10 per light. The integration
   never uses another integration's internals (decision 2026-12-29, §13).
3. **Client, v1:** a **cross-platform Python CLI** (`pip install`). Windows WASAPI loopback first;
   Linux via the PulseAudio/PipeWire monitor source; macOS needs a loopback driver
   (e.g. BlackHole), documented but not bundled.
4. **Analysis runs on the client.** Only compact frames go over the network, about 20/s: intensity 0–1,
   frequency hue, beat flag, and for recognising songs a 32-bit fingerprint and the levels of every 21 ms.
   Never audio. HA recognises the songs; that has to stay under 5 % of one core of a Raspberry Pi 4.
5. **Two colour modes**, selectable per light in HA:
   - `scroll`: hue moves slowly round the wheel (period configurable); brightness = intensity.
   - `frequency`: hue follows the spectral centre relative to the song's own recent range
     (bass = red … treble = violet); brightness = intensity.
6. **Brightness** follows one of two client-side measures, selectable per light (§8):
   - `bass` (**default**): low end only (<150 Hz) against its own last 5 s, instant attack,
     ~80 ms release, so the light pulses with the kick drum and bass line.
   - `whole`: the whole-spectrum analyser ("algorithm D"): per-band adaptive level + onset
     flux + 20 s section energy, instant attack, ~130 ms release.
   Floor, ceiling and beat boost are configurable per light.
7. **When a session ends**, whether the client stops or disconnects, or a light's
   *Follow music* switch is turned off, every affected light returns to the state it was in
   before the session. Silence alone does **not** end a session (decision 2026-12-06: ending on
   2 s of silence flipped lights between music and normal at every song gap and in games);
   `--stop-after-silence` opts back into that.
   **Music never turns a light on** (decision 2026-12-29): a light that is off is left alone. It joins
   when someone turns it on, and one that is turned off during the music stays off, also when the
   session ends.
8. **License: MIT.**
9. **Known songs are sent early.** Home Assistant saves the levels of music it gets for the first time and
   recognises that music by its sound when it plays again, without an account or a lookup service. From
   then on it uses the saved levels ahead of the music, so that each light can start by its own delay
   early. A first play, and anything not recognised, is followed live as before.
   This lives in the integration and not in a client (user, 2026-12-31), so that any client gets it, songs
   learned on one computer work for all, and the songs can be managed in HA.
   - **What is saved:** title, artist, levels and fingerprints, no audio. By default only sound that has a
     title in the computer's media player; a switch saves everything.
   - **SD cards** (user, 2026-12-31): a known song costs one read when it starts (one for each version or
     part of it), a new one costs one write when it ends, and so does one that was known only in part.
     Playing a complete known song writes nothing until the session ends.
   - **For any light:** the music is saved, not what the lights did, so a song works with lights that were
     added later, and in another home (user, 2026-12-31).
   - **Export and import** (user, 2026-12-31): some or all songs can be downloaded as one file in HA, as a
     backup, for another HA or for a friend, and read in again. Nothing is shared by itself.
   - **Control:** saved songs can be listed, deleted one by one or all at once in HA. On by default; one switch
     in HA turns saving and early commands off for all lights, `--live` does it for one computer. Each light
     has its own delay, which the user can tune in HA while the music plays.
10. **Calibrating a light's delay.** Each light has a *Calibrate* switch in HA. The client then plays a
   steady click and only that light flashes with it, so the user can move the delay until the two
   coincide. It turns itself off a minute after the start or the last change of a setting. A switch and not
   a button, so that the user sees that it is on (user, 2026-12-31). It never starts by itself, and like music it never turns a light on.

## 3. Device facts (Tuya fan-light, measured)

Nothing shipped depends on these since 0.2.0. They are kept for a possible future fast path (§11).

| Fact | Evidence |
|---|---|
| `DP21 = music` puts the light in music mode; DP 27 then sets colour | camera test, 2026-12-06 |
| DP 27 string: `M HHHH SSSS VVVV BBBB TTTT` (mode 0 = jump, 1 = fade; hex, H 0–360, S/V 0–1000) | camera test |
| Jump mode follows 8 Hz square waves at full depth; fade mode smooths over ~0.3–0.5 s | `synth_response.png` |
| The device stops broadcasting discovery while a client is connected | tcpdump, 2026-12-06 |
| DP 27 is not reported in status (send-only) | status reads |
| Wi-Fi jitter (avg ~270 ms, spikes to 3 s) causes occasional 1–3 s stalls | ping from the HA host |
| Cloud data model: DP 27 `music_data` and DP 28 `control_data` are write-only strings; DP 28 is "real-time preview" data | QueryThingsDataModel, 2026-12-06 |
| White and RGB are separate channels mixed through DP 51 (`mix_rgbcw`, raw: switch bits, HSV, white brightness, white temp); DP 20 is master power for both | app capture, 2026-12-06 |
| DPs 33, 35 and 51 are push-only: never in status, ignore UPDATEDPS and named DP_QUERY | tinytuya, 2026-12-06 |
| A same-value write to DP 22 or 23 makes the device push DP 51, but also switches it to white only (RGB bit cleared) and leaves DP 21 unchanged | tinytuya, 2026-12-06 |
| Leaving a scene for white needs an explicit DP 21 = `white`; DP 22/23 writes alone keep the scene running | HA test, 2026-12-06 |

## 4. Architecture

```
 desktop                                      Home Assistant
┌──────────────────────────┐   HA websocket  ┌───────────────────────────────────────────┐
│ mrl-client (CLI)         │   (wss/ws, LLAT)│ custom_components/music_reactive          │
│  loopback capture        │ ──────────────► │  websocket cmd: music_reactive/frame      │
│  Analyzer D → levels     │   ~20 frames/s  │  Session (per client)                     │
│  fingerprints, title     │ ◄────────────── │   ├─ Follower: known song? → early frame  │
└──────────────────────────┘   acks/config   │   │    └─ Store ⇄ .cache/music_reactive   │
                                             │   └─ GenericLightDriver → light.turn_on   │
                                             │        (5/s by default, at most 10/s)     │
                                             │  entities: mode, floor, punch, cycle,     │
                                             │     delay, enabled, session active        │
                                             └───────────────────────────────────────────┘
```

- **Transport:** HA's own websocket API, authenticated with a long-lived access token, using a
  custom command registered by the integration. That means no new port and no new auth system,
  and it works anywhere the HA frontend works.
- **Colour is computed in HA**, from the frame plus the per-light settings, so changing mode or
  floor in HA takes effect immediately with no client restart.

## 5. Security model *(weighted heavily: LAN/remote write surface that controls physical lights)*

- **Surface:** one websocket command on the existing HA websocket endpoint. No new listener.
- **Auth:** HA's own. The token's user must be an **admin**, or a dedicated user granted
  access, decided in Phase 1.
- **Blast radius of a stolen token:** a stolen long-lived token already grants full HA control,
  so this adds nothing new. Within the integration, a client can only drive **lights enrolled in
  the integration's config**, never arbitrary entities.
- **Abuse limits:** frames are rate-limited per client (≤30/s, extras dropped); each value is
  clamped; a malformed frame closes the session.
- **Device keys:** never seen by this integration. Lights are driven only through HA's light actions.
- **Client config:** the token is stored in the OS keyring when available, otherwise in a
  `0600` config file; it is never logged.
- **Saved songs:** for every 21 ms of sound the client sends HA a 32-bit fingerprint and the levels, and the
  title the media player shows. That is too little to turn back into sound, but someone with the files could
  check whether a particular recording was played, and the titles show what was listened to. Sound without a
  title (calls, games) isn't saved unless the user asks for it. The files are readable by HA's user only, in
  HA's `.cache` folder, which HA leaves out of its backups; they leave it only when an administrator exports
  them. At most 55 hours is kept (the longest unused go first), and nothing is saved with less than 300 MB
  free. The user can delete them in HA; deleting the *General settings* entry deletes them all. Turning the
  switch off also discards the song that is being recorded. Titles are cut at 200 characters; sound is at
  most 128 blocks a frame.
- **Exporting songs:** the options menu, which only administrators can open, makes a download link. It is
  signed for that user and works for 10 minutes, for anyone who has it; the download also checks that the
  user is an administrator. Only the songs of the last link made can be fetched, by a random key. Nothing is
  written to the disk for it. Whoever gets the file can see the titles and could check whether a particular
  recording is in it.
- **Importing songs:** the file may come from anyone. Names in it are never used as paths, every size is
  checked before and while unpacking, also that of the list of contents, control characters are taken out of
  titles, and what isn't a song of 30 s to 10 min is skipped. The 55 hours and 300 MB hold here too, and no
  song is replaced or deleted. Uploads go through HA's own upload (100 MB at most).
- **Calibrating:** the switch makes the client's computer play a click, for a minute at a time and only
  while the client runs a session. The sound is fixed; Home Assistant can't choose what is played. Nothing
  is saved meanwhile, and a song that is being recorded is discarded.
- **Early frames:** "how far ahead" is clamped to 0–0.5 s, and at most 0.5 s of frames is held.

## 6. Invariants

1. Only enrolled lights are ever touched.
2. A light's state is captured when it joins (at session start, or when it comes on later) and
   restored at session end (timeout 5 s with no frames), unless the light is off by then. What is
   captured is the light's HA state, and only values that were actually read are put back; nothing is
   guessed. HA doesn't report the look of a light that is off, so such a light is not driven. The one
   thing sent to a light that is off or going off is someone's own "turn off" again: at once if a music
   command was already on its way when they gave it, and at most twice more if the light is on 2, 4 or
   6 s after it although nobody turned it on through HA. Only if a command of ours ended less than
   5 s before, because a light can still finish that one (seen on a hub: on again 2.7 s after "off").
3. Streamed updates within a session: no more than 5/s per light by default, and never more than
   10/s whatever the user sets. A restore, or the start of a new session, is sent in addition.
4. The client holds no device keys and talks only to HA.
5. With no session active, the integration sends nothing to any light.
6. Never more than one streamed command in flight per light. After a slow (≥0.5 s) or failed
   command the light rests for twice the previous interval, up to 4 s; it recovers gradually. A light that drops offline gets half the
   rate for the rest of the session. Lights whose integration doesn't wait for the device (Tuya Local)
   show only failures and dropouts, not lag.
7. Held early frames are dropped when the session or the light's part in it ends, and when a live frame
   arrives. Early frames follow the same limits as live ones (3 and 6).
8. When the sound stops matching the saved song, the lights go back to live frames within about half a second.
9. Playing a complete known song writes nothing to the disk until the session ends. Reading and writing never block HA's event loop.

## 7. Tech stack

Integration: Python, HA core APIs (`websocket_api`, config flow, `select`/`number`/`switch`
platforms), HA's light actions and `numpy` (part of HA). Client: Python ≥3.11, `numpy`, `soundcard`
(WASAPI/Pulse/CoreAudio), `websockets`, `keyring`, and on Windows `winrt` for the song title.
Tests: `pytest`, `pytest-homeassistant-custom-component`. CI: GitHub Actions running ruff,
pytest, the HACS validation action and hassfest; Marketplace inclusion needs both actions passing
with no ignored checks, plus a full GitHub release.

## 8. Analyzer D (client)

48 kHz mono, 2048-point FFT, 1024 hop, 24 log bands from 40 Hz to 12 kHz, with a bass emphasis
of 1.6× at the low end falling to 0.7× at the top.
- `hit`: weighted positive per-band z-score against 3 s running statistics, plus positive
  spectral flux; normalised by a slowly decaying peak.
- `section`: weighted loudness against the 10th–95th percentile of the last 20 s.
- `intensity = (envelope(0.5·section + 0.6·hit))^1.3`, with instant attack and ~130 ms release.
- `bass`: weighted bass-band level (<150 Hz) against its 20th–98th percentile over 5 s;
  instant attack, ×0.75 per 21 ms block release (~80 ms), raised to the power 1.5.
- `hue_f`: log spectral centroid against its 5th–95th percentile over 20 s, mapped to 0–280°,
  smoothed with a ~300 ms time constant.

Prototype and comparison plots: `research/` (§13).

### Known songs (integration; the client makes the fingerprints)

- **Fingerprint:** one 32-bit word per 21 ms block: 4096-point FFT, 33 log bands from 200 Hz to 4 kHz,
  signs of the level differences between neighbouring bands and over two blocks. Independent of volume.
- **In memory:** every fourth word of all songs, sorted (19 MB for 1,000 songs), and the last six songs
  that played.
- **Finding a place:** another title makes HA read the songs with that title. Without one, a song is read once
  two of the words in memory point to the same place in it, six a minute at most. The last 1 s of sound is then
  compared with the songs in memory: fewer than 25 % of the bits may differ. Silence never counts. So the
  title only chooses the file; the sound decides, and finds the exact place.
- **Following:** ten times a second the last 0.5 s is compared at the expected place and one block either
  side (capture loses about 1 s of sound in 40 min). Three checks in a row over 35 % end it, and the
  search starts again.
- **Recording:** sound that isn't recognised becomes a new song, until 1 s of silence, another title, a
  known song or 10 min, and is saved if it lasted 30 s. A song starts with the 2.7 s before it, so that
  going from one to the next doesn't interrupt the lights. What is being recorded can be found after 10 s,
  so a song that is started again, or repeats itself exactly, is early on its first play too.
- **Songs heard in part:** at least 5 s that follow the end of a saved song, or lead up to its start, under
  the same title are joined to it, up to 10 min in all: one new file, and the old ones are deleted. So a
  song that was skipped early, or heard from the middle, is complete after the next play. Parts that don't
  touch stay apart until something fills the hole; the list shows them as one.
- **File:** one per song, about 35 KB (`MRLsong2`, described in `songs.py`): details, the words of every
  other block, and the levels of every block in 64 steps, compressed. The words come in two halves, and at
  the first session after a restart only the first is read. Words are compared at the places that have one,
  so the place is still exact to one block. When songs were last played is written after the session.
- **Sending a known song:** by the same rules as live music (§6.6), only earlier.
- **Export:** a plain zip of the files. An import skips songs that are here already: the same sound, or the
  same title and artist with a length within 3 s.

### Calibrating (client)

- **Click:** 20 ms of a decaying 1 kHz tone every 2 s, on the output device that is captured (on macOS on
  the default one, because the captured one is a loopback driver).
- **Same clock as a known song:** the client finds the click in the captured sound by its shape, fits a
  line through the last 8 and predicts the next one. So the flash is timed like a hit in a known song,
  and half a frame later, as such a hit is on average. Speaker delay (Bluetooth) is in it too.
- **Flash:** 0.5 s bright, then dark (10 %, or the light's own maximum if that is lower) until the next
  click. The level is sent 20 times a second like music, and the two changes carry their exact moment.
  Sending only the changes left a light bright when it was busy during both (seen 2026-12-31).
- **Failure:** if the click can't be played or isn't heard for 6.5 s, the client says so and the switch
  shows an error.

## 9. Session protocol (draft)

`music_reactive/start {client_name}` → `{session_id, lights:[…], fps:20, max_ahead:0.5, known_songs}`
`music_reactive/frame {session_id, i, f, l, b, a, c, s, t}` (no reply; fire-and-forget)
`s` is the sound since the last frame in base64: per 21 ms block the fingerprint (32 bits, little-endian),
then a byte each for bass, whole mix, hue and flags (1 = beat, 2 = sound). `t` is the age of the newest block in
seconds. If HA knows the song, it uses its levels from further on instead of `i`, `f`, `l` and `b`.
`known_songs` is the switch in HA; an event `{known_songs}` follows when it changes. The client sends `s` and
titles only while it is true, so either side can be older. An event `{early}` says whether the song is known.
`music_reactive/playing {session_id, title, artist}` is sent when that changes; empty when nothing plays.
`a` is how many seconds ahead of the music the frame is (default 0 = live). The integration holds an early
frame until the light's own delay before its moment; a live frame goes out at once.
`music_reactive/calibrate {session_id, active}` is the client's answer to an event `{calibrate: true}`: it
is clicking and has heard itself (`true`), or it can't (`false`, also later on). From `true` on, the frames
are flashes, marked with `c`, and go only to the light whose switch was turned on; the others are released.
An event `{calibrate: false}` ends it. Flashes that arrive later, and music that arrives during it, are
dropped. A client that doesn't answer within 8 s is too old; the switch says so.
`music_reactive/stop {session_id}`
When Home Assistant shuts down, it first ends the session and waits until the lights are seen to be back (at
two looks in a row, 3 s apart, because a late music command can still undo the restore, which is then repeated;
10 s at most) and the songs are saved (HA allows 20 s); a `start` that arrives then is refused. This is a
shutdown job, because at HA's stop event the tasks that send to the lights are cancelled already (up to 0.2.1
a restart during music left the lights in the music's last colour).
Server-side: if no frame arrives for 5 s, the session ends and lights are restored. The client
keeps sending through silence (lights rest at their floor); only with `--stop-after-silence N`
does it stop the session after N s below the RMS floor.

## 10. Phased build

1. **Integration core:** config flow (pick enrolled lights), websocket commands, SessionManager,
   GenericLightDriver, restore-on-end. Tests.
2. **Tuya fast path:** shipped in 0.1.0 through tuya_local's internals, removed in 0.2.0 (§13).
   A replacement is future work (§11).
3. **Client CLI:** capture, Analyzer D, websocket session, `mrl-client login/run/devices`.
4. **HA entities:** mode, floor, punch, cycle, enabled, session-active sensor.
5. **Known songs (0.3.0):** fingerprints and titles from the client; saving, finding and following, early
   frames, the *Light delay* setting and the *Calibrate* switch in the integration. Released only if the
   camera shows clearly more hits in time than live on two different lights, three passes each (met, §13).
6. **Release:** README, hacs.json, CI (HACS action + hassfest), full GitHub release v0.1.0, PyPI publish for the
   client, then a PR adding the repo to hacs/default (the Marketplace catalog).

## 11. Future / non-goals

- Not a Supervisor add-on. No phone client in v1. No Spotify API dependency.
- Future: a Tuya fast path (≤10 updates/s), only through a **public action in a Tuya Local release**
  that accepts music data. As of Tuya Local 2026.12.1, a few device configs offer it as a text entity
  (`text.set_value`); the reference fan's doesn't, and it is untested. Conditions:
  - Restore only what was read: if the mode could not be read, leave it alone; otherwise put back
    exactly that value, including `music`.
  - Camera-test DP 28 (`control_data`) with the DP 27 frame format first. If it drives colour and
    brightness without switching DP 21 to `music`, prefer it: there's no mode change to undo.
  - The reference fan's tuya_local config is on a fork branch and has to be accepted upstream too.
- Future: per-pixel effects for addressable lights (WLED already covers this), multiple
  simultaneous clients.
- Future: **light groups** (user, 2026-12-31): several lights act as one. Either each follows its own part
  of the spectrum (four cans: bass, low mids, high mids, treble), or hits move from light to light. Taking
  turns also gives each light a rest, so a group of slow lights can show hits that one alone misses. Turns
  work with the songs saved today; the spectrum needs more bands from the client and in the file, so those
  songs would have to be heard once more. As now, the music is saved and each light's part is worked out
  while it plays, so any number of lights can use a song.
- Future: titles on Linux (MPRIS) and from HA media players.
- Future: `mrl-client learn FOLDER`, to analyse the user's own music files so that even the first play is
  early. No downloading of music from streaming or video services.
- Future: calibrating without the user, with a webcam that sees the light.

## 12. Configuration surface

Integration (UI): enrolled lights; per light: mode (`scroll`/`frequency`), floor (0–1000),
punch (0–1), scroll period (s), enabled, light delay (0–500 ms, default 200 ms; known songs only). For all
lights, in an entry of its own that the integration adds (*General settings*): send known songs early, also save sound without a title, the list of saved songs, export and import.
Client: HA URL, token, audio device (default = system output), silence threshold, `--live`.

## 13. Resolved decisions

| Decision | Chosen | Why |
|---|---|---|
| Light scope | every HA light through `light.turn_on` | broad appeal; public API only |
| Tuya fast path | removed in 0.2.0 | HACS review 2026-12-29: it drove tuya_local's private connection, which any Tuya Local release can break; may return through a public action (§11) |
| Default rate | 5/s (was 2/s) | camera test 2026-12-29: at 2/s none of three lights (Hue, IKEA, Tuya) showed the beat; Hue takes about 0.2 s per command, so more doesn't help it |
| Brightness of an update | loudest since the last look, or the newest if that isn't visibly brighter; the average for a light that needs longer than 0.35 s between updates | 219 bass hits of recorded music: at 5/s loudest shows 96 % of them, newest 75 %; at 2/s none shows hits, and the average follows the swells best |
| When to send | when brightness moves by about 1/8 of its range or the colour visibly shifts, or after 1 s without an update if the light is free (§6.6); colour only if it moved or is over 1 s old | camera test 2026-12-29, same recorded music, against a fixed 5/s: a Hue bulb over ZHA shows 54 % of hits within 0.2 s instead of 37 %, with a third fewer commands; delay 0.34 s instead of 0.51 s on IKEA over Matter, where the back-off cut the rate by a further third in two of three passes; inconclusive on the Tuya fan. Results vary by 10–20 points between runs. Many lights take colour and brightness as two commands |
| Known songs | saved levels, sent early; not a plan of flashes | camera test 2026-12-30 on IKEA over Matter, 38 hits, one pass each: live 13 % of hits in time, 0.3 s early 89 %, one planned flash per hit 45 % (it dropped hits close together). The live run shifted on paper gives 61–68 %, so expect large differences between runs. Installed build, 2026-12-31, three passes of 38 hits each: IKEA over Matter live 7 %, 0.2 s early 69 %, 0.3 s early 50 % (it slowed down in three of nine rounds); Hue over ZHA live 65 %, 0.2 s early 61 %, 0.15 s early 85 %. Final build, 2026-12-31, three saved Spotify songs with about two hits a second, three passes each: IKEA over Matter live 15 %, early 40 %; Tuya fan light live 14 %, early 39 %; of the hits at least 0.8 s apart, 59 % on both |
| Recognising a song | by sound; the title only says which files to read | Spotify test 2026-12-31, ten songs saved, then seven jumps into six of them: found after about 1 s of sound, 2.2 s at most, never a wrong song; 90 % of bass hits known 0.3 s ahead, 17 % of the predicted ones extra. A lookup in 150 h of scrambled fingerprints took under 1 ms and gave no wrong match in 862 tries. One song had the same title in two versions, 10 s apart, so its title and position pointed to the wrong place |
| Where songs are saved | in the integration, not in the client | any client gets them, they can be managed in HA, and one memory serves all computers (user, 2026-12-31). The client's version read all songs into memory at the start (2 MB per hour of music) and wrote to a file each time a song was recognised, which doesn't suit an SD card. Measured on a Raspberry Pi 4 with 1,000 songs: 2.4 % of one core during new music, 0.9 % during known music, a song read from the SD card in 4 ms. On recorded Spotify sessions with 980 other songs saved: known 0 to 1.4 s after the start with titles, 0 to 3.2 s without, no wrong song, no needless read |
| File format | our own | no open format fits (checked 2026-12-31). FSEQ (xLights, Falcon Player) holds finished channel values for one fixed set of lights. Chromaprint/AcoustID makes one fingerprint every 124 ms, for identifying whole files; finding the place needs 21 ms. JAMS is JSON for music research, with beats but no fingerprints |
| Size of a song | 35 KB instead of 85 KB | every other word, and the levels compressed. On the same Spotify sessions with 400 other songs: found just as fast, no wrong song, 13 MB instead of 33 MB. The words themselves don't compress (2 %); levels at half the rate would save only 4 KB more and blur hits by 21 ms |
| How often a known song is sent | when it changes visibly, like live music; not on the beat of a fixed tempo, and without looking at what comes next | 37 min of recorded music, 3,385 hits, on paper, share shown in time at 5/s: 71 % like live music, 60 % in steps on the tempo, 81 % if a step is left out or waits when a hit follows closely. On real lights that last one made no difference: 60 pairs of filmed passes on two lights, 2026-12-31, −1 ± 4 points and 5 % fewer commands, so it was left out |
| Exporting songs | a file in the browser; no shared online database | nothing to run, pay for or moderate, and nobody's listening goes online (user, 2026-12-31) |
| What is saved | sound with a title, unless a switch says everything | leaves calls out and makes the list readable; games can't be known songs anyway, their sound isn't the same twice (user, 2026-12-31) |
| Early or live | one switch for all lights, one delay per light | some lights need less and some more (user, 2026-12-31) |
| Default light delay | 0.2 s | on paper within a few points of the best for both lights measured (IKEA over Matter about 0.3 s, Hue over ZHA about 0.15 s); 0.1 s off loses much of the gain. Kept on 2026-12-31 (user), although 0.15 s looks a little safer on paper: the difference is small and each light can be calibrated |
| Calibrating | by ear and eye, with a click; not from HA's own timing | recordings of 2026-12-29 and 30: HA calls a command done after 0.07 s on IKEA over Matter and 0.02 s on the Tuya fan, but the camera sees the light change after 0.32 s (13 rises) and about 0.37 s (2 rises). The user set the Hue bulb to 0.15 s this way, which took it from no better than live to 85 % |
| Predicting beats | not used | same test: about a third of the predicted flashes were off the beat |
| Lights that are off | left off | HA doesn't report their colour or brightness, so it could not be put back; they would come on in the music's colour the next time (user, 2026-12-29) |
| Client | cross-platform CLI | simplest to build and package; tray app later |
| License | MIT | HACS norm, maximum adoption |
| Transport | HA websocket API + long-lived token | no new port, reuses HA auth |
| Where analysis runs | client | music lives there; HA stays light |
| Fan update mode, if the fast path returns | jump (DP 27 mode 0) | fade mode smooths away beats (measured) |
| Spotify Audio Analysis | not used | closed to new apps since 2024-11-27 |
| Default brightness source | bass only | live test 2026-12-06: whole-mix intensity "flashes but doesn't feel alongside the music"; bass felt right |
| Silence | keeps the session; lights rest at the floor | ending on 2 s of silence flipped lights at every song gap and in games (user, 2026-12-06) |
