# ha-music-reactive-lighting — design

Status: **0.1.0 in progress** (2026-12-06). Phases 1–4 have a first implementation; phase 2's DP 28 gate and phase 5 are open.

## 1. Why this exists

My office ceiling fan (Amico 52" RGB flush mount, a Tuya fan-light) has a "music" mode, but
the only thing that can drive it is the Tuya/Smart Life phone app listening through the
**phone's microphone**. Music in the office plays on the desktop, and nothing on the market
connects desktop audio to this light:

- Spotify's beat-level Audio Analysis API was closed to new apps on 2024-11-27.
- LedFx, SignalRGB and OpenRGB don't speak Tuya; Hue Sync and Govee only drive their own brands.
- Home Assistant light services manage roughly 1–2 updates/s on a Tuya light, too slow for beats.

Measured on 2026-12-06: the fan accepts Tuya `music_data` (DP 27) **locally**, follows it in
"jump" mode at up to **8 changes/s**, with about **0.3 s** end-to-end delay, most of it the fan's Wi-Fi.

**Core principle:** the analysis happens where the music plays (the desktop); Home Assistant
owns the lights. **No cloud, no new network port, no device keys outside HA.**

## 2. Requirements (locked)

1. **Distributed through the Home Assistant Marketplace** (built into HA since 2026.11; HACS-based
   catalog) as a community integration. It must work on every install type, including HA Container.
2. **Lights, v1:**
   - *Fast path:* Tuya lights managed by `tuya_local` that expose a music-data DP (DP 27 style),
     driven at ≤10 updates/s through **tuya_local's existing device connection**.
   - *Slow path:* any HA `light` entity via `light.turn_on`, rate-limited to about 2 updates/s.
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
8. **License: MIT.**

## 3. Device facts this design depends on (Tuya fan-light, measured)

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
│  {i, hue_f, beat, t}     │ ◄────────────── │   ├─ TuyaMusicDriver → tuya_local device  │
│                          │   acks/config   │   │     (DP21=music, DP27 @ ≤10/s, jump)   │
└──────────────────────────┘                 │   └─ GenericLightDriver → light.turn_on   │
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
- **Device keys:** never leave HA. The fast path calls tuya_local in-process.
- **Client config:** the token is stored in the OS keyring when available, otherwise in a
  `0600` config file; it is never logged.

## 6. Invariants

1. Only enrolled lights are ever touched.
2. Prior light state is captured at session start and restored at session end (timeout 5 s
   with no frames). For Tuya mix lights this includes DP 20, 21, 22, 23, 24, 25 and the DP 51
   mix, taken from tuya_local's cached values. DP 51 is push-only (§3) and must never be probed
   by writing, because the probe itself changes the light. If it is unknown at session start, the
   restore falls back to white only: DP 21 = `white` with the cached brightness and colour
   temperature.
3. No more than 10 commands/s per Tuya device, and no more than 2/s per generic light.
4. The client holds no device keys and talks only to HA.
5. With no session active, the integration sends nothing to any light.

## 7. Tech stack

Integration: Python, HA core APIs (`websocket_api`, config flow, `select`/`number`/`switch`
platforms). Fast path through `tuya_local`'s device object, with the version pinned and checked
at setup; if the internal API is missing it falls back to the slow path with a warning. Client:
Python ≥3.11, `numpy`, `soundcard` (WASAPI/Pulse/CoreAudio), `websockets`, `keyring`.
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
2. **Tuya fast path:** TuyaMusicDriver through tuya_local, with capability detection (DP 27
   present in the device config) and a fallback.
   - **Gate first:** camera-test DP 28 (`control_data`) with the DP 27 frame format. If it drives
     colour and brightness without switching DP 21 to `music`, prefer it: there's no mode
     change to undo and potentially less lag. Otherwise use DP 21 = `music` + DP 27 as measured.
   - Detection only finds lights whose tuya_local config lists DP 27. For the reference fan that
     config is on a fork branch until tuya_local accepts it upstream; until then the fan works
     only with the patched config, and other users get the generic path.
3. **Client CLI:** capture, Analyzer D, websocket session, `mrl-client login/run/devices`.
4. **HA entities:** mode, floor, punch, cycle, enabled, session-active sensor.
5. **Release:** README, hacs.json, CI (HACS action + hassfest), full GitHub release v0.1.0, PyPI publish for the
   client, then a PR adding the repo to hacs/default (the Marketplace catalog).

## 11. Future / non-goals

- Not a Supervisor add-on. No phone client in v1. No Spotify API dependency.
- Future: per-pixel effects for addressable lights (WLED already covers this), multiple
  simultaneous clients, latency compensation.

## 12. Configuration surface

Integration (UI): enrolled lights; per light: mode (`scroll`/`frequency`), floor (0–1000),
punch (0–1), scroll period (s), enabled. Client: HA URL, token, audio device (default =
system output), silence threshold.

## 13. Resolved decisions

| Decision | Chosen | Why |
|---|---|---|
| v1 light scope | Tuya fast path + generic slow path | broad appeal; Tuya is what we can test |
| Tuya transport | reuse tuya_local's connection | no second connection, no key handling |
| Client | cross-platform CLI | simplest to build and package; tray app later |
| License | MIT | HACS norm, maximum adoption |
| Transport | HA websocket API + long-lived token | no new port, reuses HA auth |
| Where analysis runs | client | music lives there; HA stays light |
| Fan update mode | jump (DP 27 mode 0) | fade mode smooths away beats (measured) |
| Spotify Audio Analysis | not used | closed to new apps since 2024-11-27 |
| Default brightness source | bass only | live test 2026-12-06: whole-mix intensity "flashes but doesn't feel alongside the music"; bass felt right |
| Silence | keeps the session; lights rest at the floor | ending on 2 s of silence flipped lights at every song gap and in games (user, 2026-12-06) |
| Restore when DP 51 is unknown | white only, from cached brightness/temp | probing DP 51 changes the light (§3) |
