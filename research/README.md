# research/

Prototypes and measurement tools behind the design decisions in [PLAN.md](../PLAN.md). Not shipped,
not maintained, kept so the measurements can be repeated.

| File | What it is |
|---|---|
| `analyzer_d.py` | Analyzer D: per-band adaptive level, onset flux and section energy → one intensity, plus a spectral-centroid hue. The client will use this. |
| `intensity_lab.py` | Compares intensity measures offline on recorded clips (`rec_audio.py` records them). |
| `music_sync.py` | First end-to-end prototype: desktop audio (WASAPI loopback) → DP 27 strings. Windows only (`soundcard`). |
| `relay_stdin.py` | Device-side relay for `music_sync.py --via-ssh`: puts the light in music mode, forwards DP 27 lines, restores white on exit. |
| `tune.py` | Runs `music_sync.py` while filming the light with a webcam; plots sent vs. measured brightness and reports lag. |
| `musicseq.py`, `musictest.py` | First DP 27 proof: a fixed colour/brightness sequence, filmed. |
| `synthseq.py`, `synthtest.py` | Square-wave and ramp response test of jump vs. fade mode; produced `synth_response.png`. |

## Settings

Nothing device-specific is stored in these files. They read:

| Variable | Used by | Meaning |
|---|---|---|
| `TUYA_DEVICE_ID`, `TUYA_HOST`, `TUYA_LOCAL_KEY` | device scripts | The light to talk to |
| `TUYA_VERSION` | device scripts | Tuya protocol version (default 3.5) |
| `MRL_RUNNER` | `musictest.py`, `synthtest.py` | Command that runs a Python script from stdin on a host that can reach the light (default: local Python) |
| `MRL_RELAY_CMD` | `music_sync.py --via-ssh` | Command that starts `relay_stdin.py` and feeds it stdin, e.g. over ssh (default: run it locally) |

The camera scripts also need an `ellipse.json` (`[x, y, width, height, angle]` of the light in the
camera frame) for your own setup.
