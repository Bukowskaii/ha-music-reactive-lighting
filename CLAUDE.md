# CLAUDE.md — working rules for AI sessions

## Workflow
- **Never commit or push without explicit approval from the owner in this session.** Propose the
  diff and commit message first.
- Propose before implementing anything that changes PLAN.md §2 (locked requirements), §5
  (security model) or §6 (invariants). These are design changes, not implementation details.
- Conventional commits: `type(scope): imperative summary`, one concern per commit. Scopes:
  `integration`, `tuya`, `client`, `analyzer`, `docs`, `ci`.
- This repo is **public**: no homelab hostnames, IPs, device IDs, local keys or tokens in code,
  docs, tests or fixtures.

## Architecture crib
- `custom_components/music_reactive/`: the HA integration (websocket commands, session
  manager, drivers, entities).
- `client/`: the `mrl-client` CLI (audio capture, Analyzer D, websocket session).
- `research/`: prototypes and measurement tools behind the design decisions; not shipped.
- Tuya fast path: DP21=`music`, then DP 27 strings `M HHHH SSSS VVVV BBBB TTTT` in jump mode
  (M=0), ≤10/s. See PLAN.md §3 for the measured device facts.

## Checks before proposing a commit
`ruff check .`, `ruff format --check .`, `pytest tests` (HA harness: Linux only, run it in
Docker on Windows, `--cpus=2`) and `pytest -p no:homeassistant client/tests` (HA's plugin blocks
the sockets the client tests need).
