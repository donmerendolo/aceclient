"""Minimal Ace Stream live client.

    aceclient <content_id | file.acelive | http://.../x.acelive> [-o out.ts | --http PORT]
    aceclient --http 6878    # engine-like server: /ace/getstream?id=<content_id>
    aceclient -c config.toml # settings from a file, re-read when it changes

Opens a player (mpv, vlc or ffplay; --player to choose) and streams into it.
Piped or with -o, writes the MPEG-TS stream there instead.
Docs: https://github.com/donmerendolo/aceclient
"""

import argparse
import asyncio
import concurrent.futures
import contextlib
import logging
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tomllib

from . import about, probe, status
from .channel import Channel
from .config import (
    ConfigFile,
    Settings,
    apply,
    cfg,
    config_candidates,
    validate,
)
from .index import describe, live_index
from .listen import listener
from .playlist import keep_warm
from .resolver import resolver
from .server import serve_http
from .swarm import ChannelDead
from .transport import content_id, load_source


def check(sources):
    """Print what Ace's index of live channels says about each channel."""
    index = live_index()
    for src in sources:
        try:
            t = load_source(src)
        except Exception as e:  # noqa: BLE001 - report and go on with the next one
            print(f"{src}  cannot resolve: {e}")
            continue
        print(f"{t.content_id}  {t.name.strip()}\n    {describe(index, t.infohash)}")


async def main_async(args, config):
    # cap blocking-I/O worker threads: glibc creates per-thread malloc arenas
    # that retain freed memory on Linux; UDP tracker announces run on the loop
    asyncio.get_running_loop().set_default_executor(
        concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="io")
    )
    background = [asyncio.create_task(listener.run())]
    if cfg.server.port:
        background.append(asyncio.create_task(keep_warm()))
        background.append(asyncio.create_task(resolver.keep_transports()))
        background.append(asyncio.create_task(probe.run()))
    if config:
        background.append(asyncio.create_task(config.watch()))
    try:
        chan = await Channel.open(args.source) if args.source else None
        if cfg.server.port:
            await serve_http(chan)
            return
        await play(chan, args.output, args.player_cmd)
    finally:
        for t in background:
            t.cancel()
        await asyncio.gather(*background, return_exceptions=True)


PLAYERS = ("mpv", "vlc", "ffplay")


def player_cmd(player):
    """The command that plays MPEG-TS from its stdin: --player / stream.player as
    given, else the first of PLAYERS installed, else None."""
    if player:
        # Windows parses a command line itself, quotes around paths with spaces included
        return player if os.name == "nt" else shlex.split(player)
    found = next((p for p in PLAYERS if shutil.which(p)), None)
    return [found, "-"] if found else None


async def play(chan, output, player=None):
    to_file = output not in (None, "-")
    proc = None
    if to_file:
        f = await asyncio.to_thread(open, output, "wb")
    elif player:
        proc = await asyncio.to_thread(subprocess.Popen, player, stdin=subprocess.PIPE)
        f = proc.stdin
    else:
        f = sys.stdout.buffer

    def write(data):
        f.write(data)
        f.flush()

    async def player_closed():
        # at once, not at the next write: a stalled channel may write nothing for long
        await asyncio.to_thread(proc.wait)
        raise BrokenPipeError("player closed")

    tasks = [
        asyncio.ensure_future(chan.task),
        asyncio.create_task(
            chan.out.consume(lambda data: asyncio.to_thread(write, data))
        ),
        *([asyncio.create_task(player_closed())] if proc else []),
    ]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for t in done:
            t.result()
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if to_file:
            f.close()
        if proc:
            with contextlib.suppress(BrokenPipeError):
                # it waits for a write the player isn't reading: not in the loop
                await asyncio.to_thread(f.close)
            await asyncio.to_thread(proc.wait)


def overrides(args):
    """Command-line flags, applied over the config file on every (re)load."""

    def override(s: Settings):
        if args.http is not None:
            s.server.port = args.http
        if args.bind is not None:
            s.server.bind = args.bind
        if args.player is not None:
            s.stream.player = args.player
        if args.require_listed:
            s.server.require_listed = True
        s.peers.extra = s.peers.extra + args.peer
        if args.verbose:
            s.log.level = ["warning", "info", "debug"][min(args.verbose, 2)]

    return override


def stop_on_sigterm():
    """SIGTERM (systemctl stop, docker stop) stops aceclient as Ctrl-C does:
    asyncio cancels every task, so channels close and save what they keep,
    and the writers finish (writer.py). Without it the process just dies.
    Once: it often comes twice (systemd and timeout signal every process, uv
    run passes it on too), and a second Ctrl-C would cut the stopping short;
    a stop that hangs is killed by systemd or docker after their timeout."""

    def stop(*_):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        signal.raise_signal(signal.SIGINT)

    signal.signal(signal.SIGTERM, stop)


def main():
    ap = argparse.ArgumentParser(
        prog="aceclient",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument(
        "source",
        nargs="?",
        help="content id, acestream://id, infohash:<hex>, acestream:?infohash=<hex>, "
        ".acelive path or URL (omit with --http to serve any channel via "
        "/ace/getstream?id=... or ?infohash=...)",
    )
    ap.add_argument(
        "-c",
        "--config",
        metavar="FILE",
        help="TOML settings file (see config.example.en.toml); re-read when it "
        "changes (defaults to the user config.toml if it exists)",
    )
    ap.add_argument("-o", "--output", help="output file ('-': stdout, even a terminal)")
    ap.add_argument(
        "--player",
        metavar="CMD",
        help="player that reads the stream from stdin, used when stdout is a terminal "
        f"(default: stream.player, else the first of {', '.join(PLAYERS)} found, "
        "with '-')",
    )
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
    ap.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {about.describe()}",
    )
    args = ap.parse_args()

    override = overrides(args)
    cfg_path = args.config
    auto_config = False
    if not cfg_path:
        cfg_path = next((p for p in config_candidates() if os.path.isfile(p)), None)
        auto_config = bool(cfg_path)
    config = ConfigFile(cfg_path, override) if cfg_path else None
    try:
        if config:
            settings = config.read()
        else:
            settings = Settings()
            override(settings)
            validate(settings)
    except (OSError, ValueError, tomllib.TOMLDecodeError) as e:
        ap.error(f"config {cfg_path}: {e}" if config else str(e))
    logging.basicConfig(
        format="%(asctime)s %(message)s" if not args.check else "%(message)s",
        stream=sys.stderr,
    )
    logging.getLogger().addHandler(status.capture)
    apply(settings, started=False, notices=config.notices if config else [])
    if auto_config:
        logging.getLogger("ace").info("using config %s", cfg_path)

    if args.check:
        logging.getLogger().setLevel(logging.WARNING)
        return check(args.check)
    if not args.source and not cfg.server.port:
        ap.error("a source is required unless --http (or server.port) is given")
    if args.source and not (
        content_id(args.source)
        or args.source.startswith(("http://", "https://"))
        or os.path.isfile(args.source)
    ):
        ap.error(
            f"source {args.source!r} is not a content id, URL or .acelive file "
            "(note: -v takes no value, repeat it instead: -v / -vv)"
        )
    args.player_cmd = None
    if (
        args.source
        and not cfg.server.port
        and args.output is None
        and sys.stdout.isatty()
    ):
        args.player_cmd = player_cmd(cfg.stream.player)
        if not args.player_cmd:
            ap.error(
                f"no player found ({', '.join(PLAYERS)}): give one with --player, "
                "pipe the output (| mpv -) or use -o FILE"
            )
    stop_on_sigterm()
    with contextlib.suppress(KeyboardInterrupt, BrokenPipeError):
        try:
            asyncio.run(main_async(args, config))
        except ChannelDead:
            sys.exit(1)  # already logged by Channel.ended
