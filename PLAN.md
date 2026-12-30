# ha-music-reactive-lighting — design

Status: **0.2.1** (2026-12-30). The Tuya fast path shipped in 0.1.0 and was removed in 0.2.0 after the
HACS review (§13). Phases 1, 3 and 4 are implemented; phase 5 is open.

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
4. **Analysis runs on the client.** Only compact feature frames go over the network
   (intensity 0–1, frequency hue 0–360, beat flag, about 20/s). HA's CPU cost is negligible.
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
│  Analyzer D → frame      │   ~20 frames/s  │  SessionManager (per client, per light)   │
│  {i, hue_f, beat, t}     │ ◄────────────── │   └─ GenericLightDriver → light.turn_on   │
└──────────────────────────┘   acks/config   │        (5/s by default, at most 10/s)     │
                                             │  entities: mode, floor, punch, cycle,     │
                                             │            enabled, session active        │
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

## 6. Invariants

1. Only enrolled lights are ever touched.
2. A light's state is captured when it joins (at session start, or when it comes on later) and
   restored at session end (timeout 5 s with no frames), unless the light is off by then. What is
   captured is the light's HA state, and only values that were actually read are put back; nothing is
   guessed. HA doesn't report the look of a light that is off, so such a light is not driven. The one
   thing sent to a light that is off or going off is someone's own "turn off" again, if a music command
   was already on its way when they gave it.
3. Streamed updates within a session: no more than 5/s per light by default, and never more than
   10/s whatever the user sets. A restore, or the start of a new session, is sent in addition.
4. The client holds no device keys and talks only to HA.
5. With no session active, the integration sends nothing to any light.
6. Never more than one streamed command in flight per light. After a slow (≥0.5 s) or failed
   command the light rests for twice the previous interval, up to 4 s; it recovers gradually. A light that drops offline gets half the
   rate for the rest of the session. Lights whose integration doesn't wait for the device (Tuya Local)
   show only failures and dropouts, not lag.

## 7. Tech stack

Integration: Python, HA core APIs (`websocket_api`, config flow, `select`/`number`/`switch`
platforms) and HA's light actions. Client: Python ≥3.11, `numpy`, `soundcard`
(WASAPI/Pulse/CoreAudio), `websockets`, `keyring`.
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

## 9. Session protocol (draft)

`music_reactive/start {client_name}` → `{session_id, lights:[…], fps:20}`
`music_reactive/frame {session_id, t, i, h, b}` (no reply; fire-and-forget)
`music_reactive/stop {session_id}`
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
5. **Release:** README, hacs.json, CI (HACS action + hassfest), full GitHub release v0.1.0, PyPI publish for the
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
  simultaneous clients, latency compensation.

## 12. Configuration surface

Integration (UI): enrolled lights; per light: mode (`scroll`/`frequency`), floor (0–1000),
punch (0–1), scroll period (s), enabled. Client: HA URL, token, audio device (default =
system output), silence threshold.

## 13. Resolved decisions

| Decision | Chosen | Why |
|---|---|---|
| Light scope | every HA light through `light.turn_on` | broad appeal; public API only |
| Tuya fast path | removed in 0.2.0 | HACS review 2026-12-29: it drove tuya_local's private connection, which any Tuya Local release can break; may return through a public action (§11) |
| Default rate | 5/s (was 2/s) | camera test 2026-12-29: at 2/s none of three lights (Hue, IKEA, Tuya) showed the beat; Hue takes about 0.2 s per command, so more doesn't help it |
| Brightness of an update | loudest since the last look, or the newest if that isn't visibly brighter; the average for a light that needs longer than 0.35 s between updates | 219 bass hits of recorded music: at 5/s loudest shows 96 % of them, newest 75 %; at 2/s none shows hits, and the average follows the swells best |
| When to send | when brightness moves by about 1/8 of its range or the colour visibly shifts, or after 1 s without an update if the light is free (§6.6); colour only if it moved or is over 1 s old | camera test 2026-12-29, same recorded music, against a fixed 5/s: a Hue bulb over ZHA shows 54 % of hits within 0.2 s instead of 37 %, with a third fewer commands; delay 0.34 s instead of 0.51 s on IKEA over Matter, where the back-off cut the rate by a further third in two of three passes; inconclusive on the Tuya fan. Results vary by 10–20 points between runs. Many lights take colour and brightness as two commands |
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
