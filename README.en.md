# aceclient

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/donmerendolo/aceclient/main/docs/img/status-en-dark.png">
    <img src="https://raw.githubusercontent.com/donmerendolo/aceclient/main/docs/img/status-en-light.png" width="100%" alt="aceclient's /status page: a channel playing, its peers and its log">
  </picture>
</p>

A minimal Ace Stream client for **live** channels, without the official engine. Its only dependency is `cryptography`.

> **Disclaimer.** aceclient is an independent project, not affiliated with Ace Stream or its authors. It hosts, links and indexes no content: it only speaks the Ace Stream protocol. You are responsible for what you watch and share. Like any P2P client, aceclient uploads what it downloads to other peers, and without a VPN your IP is visible to all of them.

## Highlights

- **M3U lists with only the live channels, according to Ace Stream's channel index.** Filters your lists against that index and drops the dead channels, so Dispatcharr or your player never wastes time on them. **Not working well for now, so it is off by default:** the index leaves out channels that are live, and the filter would drop them too ([#10](https://github.com/donmerendolo/aceclient/issues/10)).
- **Downloads and uploads, like a real P2P client.** Shares what it downloads with other peers, who drop those who don't upload first, with an optional speed limit.
- **Accepts incoming connections.** With port forwarding through your VPN, peers behind NAT can reach you, and channels with few peers still find the video.
- **A status page.** `/status` shows every open channel live: playing or stalled, its peers, download and upload, how old the video is, and its log; `/stats` keeps all-time totals, peaks and per-channel figures.
- **Logs that explain what happens.** Every stall says how long it lasted and whose fault it was (the emitter, the peers or the download), and every channel that closes says why.
- **Configuration applied without a restart.** Save your changes to `config.toml` and aceclient applies them without cutting what you are watching; only the server's port and address need a restart.

Live channels only: **no VOD** (video on demand).

The full documentation is in Spanish: [README](https://github.com/donmerendolo/aceclient/blob/main/README.md) and [`docs/`](https://github.com/donmerendolo/aceclient/tree/main/docs). This page covers the essentials.

## Install

With [uv](https://docs.astral.sh/uv/), which installs Python if needed:

```bash
uv tool install aceclient-p2p     # the command is `aceclient`
```

- **A binary**, nothing to install: download yours from the [latest release](https://github.com/donmerendolo/aceclient/releases/latest) (Linux x86_64 and arm64 with glibc 2.35 or newer, such as Debian 12 or Ubuntu 22.04, Windows x86_64, macOS arm64). The macOS one is unsigned: run `xattr -d com.apple.quarantine aceclient-macos-arm64` once.
- **Docker:** `ghcr.io/donmerendolo/aceclient`, for server mode, with or without a VPN in front ([`docs/docker.md`](https://github.com/donmerendolo/aceclient/blob/main/docs/docker.md)).

## Use

```bash
aceclient <content_id>                             # opens it in mpv, vlc or ffplay
aceclient <content_id> --player "vlc --fullscreen -"
aceclient <content_id> | mpv -                     # to stdout
aceclient acestream://<content_id> --http 6878     # http://127.0.0.1:6878/
aceclient channel.acelive -o out.ts                # a local .acelive or a URL
```

From a terminal, with no `-o` and no pipe, aceclient opens the first of `mpv`, `vlc` and `ffplay` it finds and streams into it; closing the player ends aceclient. `--player`, or `player` under `[stream]` in the config file, picks another one; it has to read the stream from its stdin, usually with `-`. `-o -` writes to stdout even when it is a terminal.

`-v` / `-vv` turn the log on, `--peer HOST:PORT` adds a peer by hand, and `aceclient --check <content_id>` says whether Ace's index lists a channel as live.

### Server mode (engine-compatible: Dispatcharr, IPTV players)

```bash
aceclient --http 6878
# http://127.0.0.1:6878/ace/getstream?id=<content_id>
```

- Like the engine, `getstream` answers with a redirect (`302`) to a session's video URL, `/ace/r/<infohash>/<session>`; players and Dispatcharr follow it (with `curl`, add `-L`). `&format=json` gives the session's URLs instead, with its stats (`/ace/stat/...`) and a way to stop it (`/ace/cmd/...?method=stop`), for proxies made for the engine.
- Each channel opens on demand and is shared by everyone watching it. It closes 30 s after the last viewer leaves (`server.idle_close`).
- The `200 OK` goes out with the first video. A channel that dies first answers `503`, so Dispatcharr can fail over to its next stream.
- It listens on `127.0.0.1` only. Add `--bind 0.0.0.0` to reach it from your LAN or from Docker.
- Only 40-hex content ids in `id=` or infohashes in `infohash=` (resolved over P2P `ut_metadata`) are accepted; anything else gets `400`.
- `/ace/playlist/<name>.m3u` serves your M3U lists (with `[playlists] filter = true`, only the channels Ace's index lists as live), `/ace/playlist/index.m3u` serves Ace's public live index as a filterable M3U, and `/status` shows what every open channel and its peers are doing (`/stats`, the all-time totals). See [`docs/servidor.md`](https://github.com/donmerendolo/aceclient/blob/main/docs/servidor.md).

## Configuration

```bash
aceclient -c config.toml --http 6878
```

[`config.example.en.toml`](https://github.com/donmerendolo/aceclient/blob/main/config.example.en.toml) lists every setting with its default, and every one is optional. Without `-c`, aceclient reads the `config.toml` in `$CONFIGURATION_DIRECTORY` (`/etc/aceclient` in the Docker image) or else the per-user one, if it already exists (`%APPDATA%\aceclient\config.toml` on Windows, `~/Library/Application Support/aceclient/config.toml` on macOS, `~/.config/aceclient/config.toml` on Linux), without creating one. Command-line flags win over the file. The file is re-read when it changes, without a restart, except `server.port` and `server.bind`; removed/renamed keys and reload errors are shown in the log and on `/status`. Persistent state (`peers.json`, `paces.json`, `stats.json`, `transports/`) goes in `STATE_DIRECTORY` (`/var/lib/aceclient` under systemd/Docker) or the per-user state directory by default (`STATE_DIRECTORY=""` disables disk state).

To send all of aceclient's traffic through a WireGuard VPN, accept incoming peers through a forwarded port, or run it as a sandboxed systemd service, see [`docs/vpn.md`](https://github.com/donmerendolo/aceclient/blob/main/docs/vpn.md).

## Limits

- Live channels only: no VOD, no HLS/DASH transports.
- No DHT.
- Ace's index of live channels leaves some out, at times a whole provider's: that is why the list filter and `--require-listed` are off by default, and `--check` can call a working channel dead.
- Without port forwarding, peers behind NAT never reach you, so a channel with few peers may find none that has the video.

## Roadmap

No dates, from most wanted to most speculative: a list filter that doesn't rely on Ace's index alone, broadcasting a channel, HLS output, VOD, and DHT. Details in the [Spanish README](https://github.com/donmerendolo/aceclient/blob/main/README.md#hoja-de-ruta); tell us in an issue if one matters to you.

## Reporting a problem

Bugs go to [GitHub issues](https://github.com/donmerendolo/aceclient/issues) with `aceclient --version` and the log from `-vv`. Security issues go through [`SECURITY.md`](https://github.com/donmerendolo/aceclient/blob/main/SECURITY.md), never a public issue. Changes in each version are in [`CHANGELOG.md`](https://github.com/donmerendolo/aceclient/blob/main/CHANGELOG.md).

## License

[AGPL-3.0-or-later](https://github.com/donmerendolo/aceclient/blob/main/LICENSE).
