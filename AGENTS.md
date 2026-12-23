# aceclient: notes for agents

A minimal Ace Stream live client in Python: content id to MPEG-TS, without the official engine. Other people run it, on Linux, macOS and Windows, often as a long-lived server for Dispatcharr. The module map is in `CONTRIBUTING.md`. If a local `MEMORY.md` exists in the repository root, read it before starting.

## Before every commit

```bash
uv run ruff check && uv run ruff format --check
uv run pytest
```

All three must pass. CI runs the same on Linux, Windows and macOS: no POSIX-only assumptions (paths, `:` as a separator, shell syntax, `/dev/...`). Python and its packages go through `uv`, never `pip`.

## Tests

- One test file per module: `src/aceclient/swarm.py` is tested in `tests/test_swarm.py`.
- New logic that branches, loops or parses gets a test. A bug fix gets the test that would have caught it.
- `config.example.toml` (comments in Spanish) and `config.example.en.toml` (the same, in English) must list exactly the defaults in `config.py` (`tests/test_config.py` checks it). A new setting goes in all three, with the same comment in both languages, and in the docs page that owns its topic. A renamed or removed one goes in `RENAMED` / `REMOVED` in `config.py`, so old config files keep loading with a warning, and `contrib/prune_config.py` can fix them.

## The lab is the user's to start

`lab/run.sh` downloads and runs the official Ace Stream engine (a closed binary) and takes about 3 minutes (its scenarios run at once; `LAB_SERIAL=1` runs them one after another, about 10). Offer it when a change touches the wire protocol, piece scheduling or upload, where only the official engine can show what it does, and before a release; say what it would prove. A change to the output stream is checked instead with a test and by replaying a real recording through it (ffmpeg should find no decoding errors the input didn't have): the lab's repeats come from our own generator, not from an emitter. Run it only when the user agrees. Run it in the background, without a pipe, and report each scenario's `PASS` / `FAIL`. Details in `lab/README.md`.

## Everything from outside is hostile

Peers, trackers, the `torrentstream` resolution servers, `.acelive` files, M3U lists and HTTP clients can send anything, and peers can be anyone, including incoming ones through the VPN's forwarded port.

- Never block or loop on the event loop with their data. Bound every size and count they control.
- A malformed input is a `ValueError` (or closes that one connection), never a crash and never a hang.
- The HTTP server only accepts content ids and infohashes (40 hex characters): it must never open a URL or a local file on a client's behalf.
- Outgoing traffic leaves from `vpn.source` when it is set, through `net.py`; nothing may bypass it.

## Evidence, not assumptions

What peers, emitters and swarms do is measured, not assumed: on a recording (`[log] record`, see `docs/parones.md`), in the lab, or in the engine's decompiled code. A rule of thumb about them ("emitters re-encode what they re-send") has turned out wrong before. Where code rests on one that isn't measured yet, say so in its comment and in the docs, and prefer a check on the data itself (the same bytes, a signature) over one on what a peer says about it (a timestamp, a HAVE, its node type).

## Logging

`log.warning` is what the user must see (the default level); `log.info` is a channel's story, also shown in its `/live` card; `log.debug` is the rest. A line says what happened in words a user understands, with the channel's id prefix (`t.content_id[:8]`) when it is about one channel.

## Documentation

User docs are in Spanish; code, comments, log lines and `--help` are in English.

| Topic | Page |
| --- | --- |
| Install, use, server mode, configuration, limits, roadmap | `README.md` |
| The same essentials, short, in English | `README.en.md`: keep it in step when those change |
| Index of live channels, M3U lists, `/live`, `/stats` | `docs/servidor.md` |
| VPN, port forwarding, the systemd service | `docs/vpn.md` |
| The container image, gluetun, Docker against systemd | `docs/docker.md` |
| Uploading to other peers | `docs/subida.md` |
| Stalls and their causes | `docs/parones.md` |
| Protocol, pace, piece scheduling, MYINFO: how it works inside | `docs/protocolo.md` |
| Development, tests, the lab | `CONTRIBUTING.md` |

Each topic has one page; others link to it instead of repeating it. User pages say what aceclient does, refuses and needs; how it works inside goes in `docs/protocolo.md`, and why a change was made goes in the commit message. Links in `README.md` and `README.en.md` are absolute GitHub URLs, because PyPI shows `README.md` and cannot follow relative ones.

## Releases

`CHANGELOG.md` is the release button: a `## [X.Y.Z] - YYYY-MM-DD` section reaching `main` publishes that version (`.github/workflows/release.yml`: PyPI, the GitHub release with binaries, the image on GHCR) once CI passes. Never add a version section unless the user asks for a release; when they do, move the `[Unreleased]` entries under it, set the same version in `pyproject.toml` (`uv version X.Y.Z`), and offer the lab first. A hand-started run of the Release workflow is a dry run: it builds and checks everything and publishes nothing.

## Changelog and commits

- A change a user can notice gets a line in `CHANGELOG.md` under `[Unreleased]`, in Spanish, in [Keep a Changelog](https://keepachangelog.com/es-ES/1.1.0/) categories, written for the person running aceclient. Internal work gets none.
- Commit subjects follow the log: `area: what changed`, in English (`resolver: unknown ids kept across restarts`). The body says what it means for the user and why it was done this way.
