"""Minimal Ace Stream live client.

    aceclient <content_id | file.acelive | http://.../x.acelive> [-o out.ts | --http PORT]
    aceclient --http 6878    # engine-like server: /ace/getstream?id=<content_id>
    aceclient -c config.toml # settings from a file, re-read when it changes

Writes the MPEG-TS stream to stdout by default (pipe it into mpv/ffplay/vlc).
Protocol notes in the project README.
"""

import argparse
import asyncio
import contextlib
import logging
import os
import re
import sys
import time
import tomllib

from .channel import Channel
from .config import ConfigFile, Settings, apply, cfg
from .index import live_index
from .server import serve_http
from .swarm import ChannelDead
from .transport import load_source


def check(sources):
    """Print whether each channel is in Ace's index of live channels."""
    index = live_index()
    for src in sources:
        try:
            t = load_source(src)
        except Exception as e:  # noqa: BLE001 - report and go on with the next one
            print(f"{src}  cannot resolve: {e}")
            continue
        entry = (index or {}).get(t.infohash.hex())
        if index is None:
            state = "index unavailable"
        elif entry:
            age = (time.time() - entry[1]) / 60
            state = f"LISTED availability={entry[0]:.2f} (updated {age:.0f} min ago)"
        else:
            state = "NOT LISTED"
        print(f"{t.content_id}  {state}  {t.name.strip()}")


async def main_async(args, config):
    watcher = asyncio.create_task(config.watch()) if config else None
    try:
        chan = await Channel.open(args.source) if args.source else None
        if cfg.server.port:
            await serve_http(chan)
            return
        await play(chan, args.output)
    finally:
        if watcher:
            watcher.cancel()


async def play(chan, output):
    to_file = output != "-"
    f = await asyncio.to_thread(open, output, "wb") if to_file else sys.stdout.buffer

    def write(data):
        f.write(data)
        f.flush()

    try:
        await asyncio.gather(
            chan.task, chan.out.consume(lambda data: asyncio.to_thread(write, data))
        )
    finally:
        if to_file:
            f.close()


def overrides(args):
    """Command-line flags, applied over the config file on every (re)load."""

    def override(s: Settings):
        if args.http is not None:
            s.server.port = args.http
        if args.bind is not None:
            s.server.bind = args.bind
        if args.require_listed:
            s.server.require_listed = True
        s.peers.extra = s.peers.extra + args.peer
        if args.verbose:
            s.log.level = ["warning", "info", "debug"][min(args.verbose, 2)]

    return override


def main():
    ap = argparse.ArgumentParser(
        prog="aceclient",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument(
        "source",
        nargs="?",
        help="content id, acestream://id, .acelive path or URL "
        "(omit with --http to serve any channel via /ace/getstream?id=...)",
    )
    ap.add_argument(
        "-c",
        "--config",
        metavar="FILE",
        help="TOML settings file (see config.example.toml); re-read when it changes",
    )
    ap.add_argument("-o", "--output", default="-", help="output file (default: stdout)")
    ap.add_argument(
        "--http", type=int, metavar="PORT", help="serve the stream over HTTP instead"
    )
    ap.add_argument(
        "--bind",
        metavar="ADDR",
        help="address for --http (default 127.0.0.1; 0.0.0.0 to allow LAN/Docker)",
    )
    ap.add_argument(
        "--peer",
        action="append",
        default=[],
        metavar="HOST:PORT",
        help="extra peer to connect to",
    )
    ap.add_argument(
        "--require-listed",
        action="store_true",
        help="with --http: answer 503 at once for channels missing from Ace's index "
        "of live channels (unpublished channels are refused too)",
    )
    ap.add_argument(
        "--check",
        nargs="+",
        metavar="ID",
        help="just report whether these channels are in Ace's index of live channels",
    )
    ap.add_argument("-v", "--verbose", action="count", default=0)
    args = ap.parse_args()

    override = overrides(args)
    config = ConfigFile(args.config, override) if args.config else None
    try:
        settings = config.read() if config else Settings()
    except (OSError, ValueError, tomllib.TOMLDecodeError) as e:
        ap.error(f"config {args.config}: {e}")
    if not config:
        override(settings)
    if bad := [p for p in settings.peers.extra if not re.fullmatch(r".+:\d+", p)]:
        ap.error(f"peers must be HOST:PORT, got {bad}")
    logging.basicConfig(
        format="%(asctime)s %(message)s" if not args.check else "%(message)s",
        stream=sys.stderr,
    )
    apply(settings, started=False)

    if args.check:
        logging.getLogger().setLevel(logging.WARNING)
        return check(args.check)
    if not args.source and not cfg.server.port:
        ap.error("a source is required unless --http (or server.port) is given")
    if args.source and not (
        re.fullmatch(r"(acestream://)?[0-9a-fA-F]{40}", args.source)
        or args.source.startswith(("http://", "https://"))
        or os.path.isfile(args.source)
    ):
        ap.error(
            f"source {args.source!r} is not a content id, URL or .acelive file "
            "(note: -v takes no value, repeat it instead: -v / -vv)"
        )
    with contextlib.suppress(KeyboardInterrupt, BrokenPipeError):
        try:
            asyncio.run(main_async(args, config))
        except ChannelDead:
            sys.exit(1)  # already logged by Channel.ended
