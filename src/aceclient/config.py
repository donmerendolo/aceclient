"""Settings: defaults < TOML file given with -c/--config < command-line flags.

The file is re-read whenever it changes. Values are looked up when they are used,
so a change applies from the next use on (next channel, next tracker round, next
request...) without restarting; only server.port and server.bind need a restart.
"""

import asyncio
import contextlib
import dataclasses
import logging
import os
import re
import threading
import tomllib
from dataclasses import dataclass, field
from typing import get_args, get_origin

log = logging.getLogger("ace")


@dataclass
class Server:
    port: int = 0  # HTTP server port; 0: no server
    bind: str = "127.0.0.1"
    require_listed: bool = False  # 503 at once for channels missing from Ace's index
    idle_close: float = 30.0  # keep downloading this long after the last viewer leaves
    # /status: log lines kept per channel, closed channels still shown, and how
    # often the page refreshes (seconds)
    status_events: int = 200
    status_closed: int = 10
    status_refresh: float = 2.0
    # seconds a peer that left stays listed, dimmed, in /status: the rows below
    # don't move at once, and you see who left
    status_gone: float = 30.0


@dataclass
class Stream:
    # reads the stream from stdin, opened when stdout is a terminal (like --player);
    # "": the first of mpv, vlc and ffplay found
    player: str = ""
    # seconds behind the newest piece to start playing: the cushion that carries
    # viewers through the emitter's own pauses (up to 14 s in a recording)
    start_behind: float = 30.0
    start_deadline: float = 20.0  # no video this long after opening: give up (503)
    dead_after: float = 60.0  # no video for this long once playing: channel is dead
    stall_skip: float = 6.0  # skip a piece nobody has after this long
    # no progress at all for this long: jump ahead, start_behind from the edge
    stall_resync: float = 15.0
    # seconds of video a viewer may have waiting before it's dropped; one that
    # reads nothing for dead_after seconds is dropped too
    viewer_backlog: float = 120.0
    # leave out stretches the emitter re-sends: the player goes on with what is
    # new (waiting for it, if not sent yet and the cushion runs out); false: pass
    # them on, only log them
    skip_repeats: bool = True
    # seconds of stream sent remembered, for repeats (they went 15-27 s back)
    repeat_memory: float = 60.0
    timestamp_gap: float = 5.0  # timestamps jumping ahead more than this: logged
    # audio timestamps this many seconds from the video's: logged (the stream
    # has audio from one moment and video from another)
    av_apart: float = 3.0
    keyframe_wait: float = 2.0  # seconds after the first data to wait for a keyframe
    # data a viewer may wait on before its first byte; and looked through for a
    # keyframe after a jump
    max_start_bytes: int = 1 << 24
    pace_span: float = 2.0  # seconds of stream timestamps needed to measure the pace
    # the pace is measured all along, over this many seconds of the source's own
    # clock: total time over pieces made, so a burst (a source catching up) and
    # the pause before it average out instead of setting it for good
    pace_window: float = 60.0
    # pieces the source made longer ago than this (by its clock and ours) are
    # not live video: not played (peers keeping an old stretch, a channel that
    # is off). Rests on the emitter's clock being right (the one measured was
    # within 0.1 s; the stamp isn't signed either). 0: no limit
    max_age: float = 600.0
    pace_wait: float = 3.0  # seconds the first video may wait for that measurement
    stall_min: float = 2.0  # output gaps shorter than this (or 3 pieces) are jitter
    # seconds after reconnecting in which a jump of the edge means stale connections
    reconnect_window: float = 5.0
    # live edge stuck on every peer: reconnect to this many first (the ones we
    # get most from); only if they come back further on are the rest reconnected
    reconnect_probe: int = 2


@dataclass
class Peers:
    extra: list[str] = field(default_factory=list)  # "host:port" tried on every channel
    max_peers: int = 20  # established connections
    max_connecting: int = 60  # connection attempts in flight
    connect_timeout: float = 4.0
    # TCP up but no handshake for this long: give up. Real peers answer in well
    # under a second; some VPNs accept connections to unreachable peers themselves
    handshake_timeout: float = 5.0
    retry_after: float = 30.0  # wait before retrying a peer that failed
    max_inflight: int = 50  # chunk requests outstanding per peer; the engine uses 50
    request_timeout: float = 10.0  # give a requested piece to someone else after this
    # how pieces are shared out, as the official engine does: each peer gets
    # pieces in proportion to how fast it has been delivering lately
    rate_window: float = 5.0  # seconds a peer's delivery speed is measured over
    # seconds of a peer's speed kept requested from it. Enough to cover the time
    # a request takes to come back (well under a second); more only leaves pieces
    # stuck on a peer that slows down, and its HAVEs behind them
    backlog: float = 2.0
    min_pieces: int = 1  # pieces any peer may have requested (new ones included)
    # chunk requests any peer may have out at once; past it, as many as it
    # delivers in `backlog` seconds (up to max_inflight). What is still to come
    # from a peer also delays its HAVE and MYINFO, which travel behind it
    min_inflight: int = 2
    # the piece due next, after urgent_min seconds, is asked of a second peer too
    # (first in its queue) when what is left of it would take urgent_factor times
    # longer on its peer than on the best other one, or it is taking that many
    # times longer than its peer usually does; the later one is cancelled
    urgent_factor: float = 2.0
    urgent_min: float = 0.5
    # a peer this many times too slow (timed out, or lost to another) in a row is
    # hung up on, if others have pieces; 0: never
    kick_slow: int = 10
    rejoin_every: float = 3.0  # retry interval for peers we hung up on to reconnect
    max_retry_wait: float = 600.0  # longest wait before retrying a silent peer
    remember: int = 8  # good peers kept per channel (peers.json), tried first
    remember_channels: int = 500  # channels peers.json keeps peers for
    # seconds a peer's newest piece may be behind the newest one it says exists;
    # further, it is watching in time shift: still downloaded from, but not used
    # to tell where the live edge is
    lagging: float = 60.0
    lagging_back: float = 45.0  # and counted again once back under this many
    edge_outlier: float = (
        30.0  # ignore HAVE claims this many seconds beyond most peers'
    )
    max_message: int = 1 << 21  # largest peer message accepted, bytes
    max_bitfield: int = 1 << 16  # pieces a peer may say it has (BITFIELD and HAVE)
    min_ping_interval: float = 5.0  # peers PING every ~10 s; more often is abuse
    max_incoming_handshakes: int = 64  # incoming connections still handshaking
    keepalive: float = 30.0  # seconds between keep-alives we send
    read_timeout: float = 120.0  # a peer that sends nothing this long is dropped


@dataclass
class Trackers:
    extra: list[str] = field(default_factory=list)  # announced on every channel
    timeouts: list[float] = field(default_factory=lambda: [2.0, 3.0])  # per UDP try
    interval: float = 60.0  # between announce rounds while we have peers
    retry_interval: float = 15.0  # between rounds while we have none
    # rounds after which, if no peer ever answered, the channel gives up
    no_peers_rounds: int = 1
    # announce threads shared by all channels (a dead tracker blocks one for up
    # to 10 s); read at start
    threads: int = 16


@dataclass
class Index:
    ttl: float = 300.0  # how long a downloaded copy of Ace's index is used
    retry_after: float = 60.0  # after a failed download, wait this long to retry


@dataclass
class Vpn:
    # local address all traffic leaves from (peers, trackers, content id
    # resolution, Ace's index); "" for the default route. See docs/vpn.md.
    source: str = ""
    # ask the VPN gateway for a forwarded port (NAT-PMP, as ProtonVPN does) and
    # accept incoming peers on it, at `source`
    port_forwarding: bool = False
    peers: bool = True  # connect to peers through `source` too; false: directly
    gateway: str = "10.2.0.1"
    # local port incoming peers are forwarded to; 0: any free one. A fixed one
    # lets the firewall open just that port on the tunnel (see docs/vpn.md)
    listen_port: int = 0
    # seconds a forwarded port is asked for; it is renewed at half of what the
    # gateway grants (RFC 6886)
    mapping_lifetime: int = 60
    mapping_retry: float = 15.0  # after a failed request


@dataclass
class Playlists:
    # name -> URL or file of an M3U with Ace channels; served at
    # /ace/playlist/<name>.m3u with only the channels in Ace's index of live ones
    sources: dict[str, str] = field(default_factory=dict)
    # lists not in sources: an http(s) URL with {name} where the name goes, e.g.
    # "http://127.0.0.1:10000/{name}.m3u". Only names of letters, digits, "_"
    # and "-" (up to 64): nothing else of the URL can be changed through it
    pattern: str = ""
    # true: only the channels in Ace's index. Off by default: the index leaves out
    # some live channels (whole providers), so it would drop them
    filter: bool = False
    workers: int = 8  # content ids resolved in parallel the first time
    # seconds before asking again about an id no server knew (or that isn't a
    # live stream); twice as long after each such answer, up to unknown_max_wait.
    # Kept across restarts, next to the resolved ids. Not about servers failing:
    # that is outage_backoff
    unknown_retry: float = 21600.0
    unknown_max_wait: float = 604800.0
    # where resolved ids are kept across restarts; "" uses $STATE_DIRECTORY (set by
    # systemd's StateDirectory=) if there is one, else they live in memory only
    cache_file: str = ""
    # the servers that resolve ids failing (no answer, errors): nothing is asked
    # of them for a while, neither for the lists nor for transport files:
    # outage_backoff seconds, twice as long after each failure in a row, up to
    # outage_max_wait; from the start again once they answer. A server asking
    # for a wait (Retry-After) gets it, up to outage_max_wait. Not about ids no server knows: that is
    # unknown_retry
    outage_backoff: float = 60.0
    outage_max_wait: float = 900.0
    refresh_every: float = (
        600.0  # seconds between passes over the lists in the background
    )
    # fetch the transport file of every listed id, not only of the channels opened
    keep_transports: bool = True
    # seconds between those requests (servers failing: see outage_backoff)
    transport_every: float = 2.0


@dataclass
class Upload:
    enabled: bool = True  # serve the pieces we have to other peers
    # seconds of the latest pieces kept to serve; memory: this times the bitrate
    keep: float = 30.0
    slots: int = 4  # peers allowed to download from us at once
    max_rate: float = 0.0  # KB/s for all channels together; 0: no limit
    max_requests: int = 256  # chunk requests a peer may have queued with us
    # who gets the slots, as BitTornado's choker (method 1): those sending us the most right
    # now (peers.rate_window), all slots but one; that one, and any left free, in
    # turn among the rest, moving on every optimistic_every seconds, so newcomers
    # get to show whether they give back. Slots are reconsidered every
    # rechoke_every seconds (a free one is filled at once), not every second
    rechoke_every: float = 10.0
    optimistic_every: float = 30.0
    min_rate: float = 1.0  # KB/s a peer must send us to be preferred


@dataclass
class Log:
    level: str = "warning"  # warning, info or debug
    status_every: float = 30.0  # seconds between a channel's status lines (info)
    # channels to record for debugging, everything they do (docs/parones.md):
    # content ids or their start ("e8cd9088"), or "all". Read when a channel opens
    record: list[str] = field(default_factory=list)
    record_dir: str = ""  # "": a records folder in the state directory, else here
    record_minutes: float = 10.0  # what is kept: the last minutes of each recording


@dataclass
class Collect:
    # gather data on every channel in the lists, to tell the live ones from the
    # dead (docs/servidor.md): server mode only
    enabled: bool = False
    # seconds between scrapes: every listed channel's peer counts, in batches
    scrape_every: float = 1800.0
    # seconds a round of probes takes: each listed channel, in turn, opened as
    # for a viewer until it gives one piece or the viewer would be turned away
    every: float = 14400.0
    db: str = ""  # "": collect.sqlite in the state directory, else this file


@dataclass
class Settings:
    server: Server = field(default_factory=Server)
    stream: Stream = field(default_factory=Stream)
    peers: Peers = field(default_factory=Peers)
    trackers: Trackers = field(default_factory=Trackers)
    index: Index = field(default_factory=Index)
    vpn: Vpn = field(default_factory=Vpn)
    playlists: Playlists = field(default_factory=Playlists)
    upload: Upload = field(default_factory=Upload)
    log: Log = field(default_factory=Log)
    collect: Collect = field(default_factory=Collect)


cfg = Settings()  # the live settings; modules read it at the moment they need a value


def ago(secs):
    """A time span for people, for the log: 40 s, 12 min, 23 h, 3 d."""
    for size, name in ((86400, "d"), (3600, "h"), (60, "min")):
        if secs >= size:
            return f"{secs / size:.0f} {name}"
    return f"{secs:.0f} s"


def state_path(name):
    """A file in the state directory systemd gives us (StateDirectory=), or None:
    without one, what would go there lives in memory only."""
    # systemd separates several directories with ":"; os.pathsep is ";" on Windows,
    # whose paths have a ":" of their own (C:\...)
    state = os.environ.get("STATE_DIRECTORY", "").split(os.pathsep)[0]
    return os.path.join(state, name) if state else None


def write_atomic(path, data):
    """Replace a file in one step, so a crash never leaves half of it behind."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    # its own name: lists filtered at once, in threads, may write the same file
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            os.remove(tmp)
        raise


RESTART_ONLY = {"server.port", "server.bind", "trackers.threads"}
LEVELS = {"warning": logging.WARNING, "info": logging.INFO, "debug": logging.DEBUG}


def coerce(value, tp, name):
    if tp is float and isinstance(value, int | float) and not isinstance(value, bool):
        return float(value)
    if get_origin(tp) is list and isinstance(value, list):
        (item,) = get_args(tp)
        return [coerce(v, item, name) for v in value]
    if get_origin(tp) is dict and isinstance(value, dict):
        k_tp, v_tp = get_args(tp)
        return {coerce(k, k_tp, name): coerce(v, v_tp, name) for k, v in value.items()}
    if (
        get_origin(tp) is None
        and isinstance(value, tp)
        and not (tp is int and isinstance(value, bool))
    ):
        return value
    raise ValueError(f"{name}: expected {getattr(tp, '__name__', tp)}, got {value!r}")


# settings that are gone: in a config file, they are ignored with a warning
REMOVED = {
    "stream.output_backlog": "now stream.viewer_backlog, in seconds",
    "peers.window": "now as many pieces as start_behind + backlog seconds take",
    "peers.outlier": "now peers.edge_outlier, in seconds",
    "vpn.mapping_renew": "renewed at half the lifetime the gateway grants",
    "peers.numbering_gap": "peers are no longer grouped by piece numbering",
    "upload.pieces": "now upload.keep, in seconds",
    "server.status_fold_after": "a closed channel's card is folded at once",
    "stream.repeat_max_skip": "a repeat is passed on when its rest can't be skipped",
    "stream.repeat_match_bytes": "a repeat always has the same bytes as well",
    "stream.reorder_tolerance": "frames are followed by their decoding timestamps, "
    "which never go back in order",
    "stream.pid_switch": "the video is followed on its first PID only",
    "peers.numbering_span": "peers are no longer grouped by piece numbering",
    "collect.peers": "a probe connects to peers as a channel does",
    "collect.listen": "a probe lasts until its piece or stream.start_deadline",
}


# renamed keys: the old name still works (with a warning); prune_config.py
# renames it in the file
RENAMED = {
    "playlists.transport_max_wait": "playlists.outage_max_wait",
}


def parse(data):
    """Settings from a dict shaped like the TOML file; unknown keys are errors,
    removed ones (REMOVED) are ignored with a warning."""
    new = Settings()
    for section, values in data.items():
        sec = getattr(new, section, None)
        if not dataclasses.is_dataclass(sec) or not isinstance(values, dict):
            raise ValueError(f"unknown section [{section}]")
        types = {f.name: f.type for f in dataclasses.fields(sec)}
        for key, value in values.items():
            if (new_name := RENAMED.get(f"{section}.{key}")) is not None:
                new_key = new_name.split(".", 1)[1]
                log.warning("config: %s.%s is now %s", section, key, new_name)
                if new_key in values:  # both: the new name wins
                    continue
                key = new_key
            if (gone := REMOVED.get(f"{section}.{key}")) is not None:
                log.warning("config: %s.%s is no longer used (%s)", section, key, gone)
                continue
            if key not in types:
                raise ValueError(f"unknown key {section}.{key}")
            setattr(sec, key, coerce(value, types[key], f"{section}.{key}"))
    return validate(new)


def validate(s):
    """Rules across values; checked again once command-line flags are applied."""
    if s.log.level not in LEVELS:
        raise ValueError(f"log.level must be one of {', '.join(LEVELS)}")
    if s.vpn.port_forwarding and not s.vpn.source:
        raise ValueError("vpn.port_forwarding needs vpn.source (the tunnel address)")
    if s.server.status_refresh <= 0:
        raise ValueError("server.status_refresh must be > 0")
    if s.playlists.transport_every <= 0 or s.playlists.refresh_every <= 0:
        raise ValueError("playlists.transport_every and refresh_every must be > 0")
    pattern = s.playlists.pattern
    if pattern and (
        pattern.count("{name}") != 1
        or not pattern.startswith(("http://", "https://"))
        or "{name}" in pattern.split("/", 3)[2]  # the host can't be chosen
    ):
        raise ValueError(
            "playlists.pattern must be an http(s) URL with {name} once, "
            "outside the host"
        )
    c = s.collect
    if min(c.every, c.scrape_every) <= 0:
        raise ValueError("collect.every and scrape_every must be > 0")
    if bad := [p for p in s.peers.extra if not re.fullmatch(r".+:\d+", p)]:
        raise ValueError(f"peers must be HOST:PORT, got {bad}")
    return s


# called with {key: (old, new)} after a change to the settings file is applied:
# recordings and collect keep what was in use when (record.py, collect.py)
listeners = []


def flat(s):
    return {
        f"{name}.{k}": v for name, sec in vars(s).items() for k, v in vars(sec).items()
    }


def apply(new, started):
    """Copy new values into cfg in place, logging what changed."""
    old = flat(cfg)
    for name, sec in vars(new).items():
        for k, v in vars(sec).items():
            setattr(getattr(cfg, name), k, v)
    # info lines are always made, for each channel's /status; the log itself
    # only shows log.level and up
    level = LEVELS[cfg.log.level]
    root = logging.getLogger()
    # and debug ones too while recording, for the recordings
    root.setLevel(min(level, logging.DEBUG if cfg.log.record else logging.INFO))
    for h in root.handlers:
        if not getattr(h, "for_status", False):
            h.setLevel(level)
    if not started:
        return
    changes = {k: (old[k], v) for k, v in flat(cfg).items() if v != old[k]}
    for key, (was, value) in changes.items():
        note = " (takes effect on restart)" if key in RESTART_ONLY else ""
        log.warning("config: %s = %r (was %r)%s", key, value, was, note)
    if changes:
        for listener in listeners:
            listener(changes)


class ConfigFile:
    """A TOML settings file, re-applied whenever it changes."""

    def __init__(self, path, override=lambda s: None):
        self.path, self.override, self.stamp = path, override, None

    def read(self):
        st = os.stat(self.path)
        self.stamp = (st.st_mtime_ns, st.st_size)
        with open(self.path, "rb") as f:
            new = parse(tomllib.load(f))
        self.override(new)
        return validate(new)

    async def watch(self, every=1.0):
        # polling a stat() is enough here: it needs no dependency and also sees
        # editors that replace the file and bind mounts where inotify is silent
        while True:
            await asyncio.sleep(every)
            try:
                st = os.stat(self.path)
            except OSError:
                continue  # being replaced, or gone: keep the current values
            if (st.st_mtime_ns, st.st_size) == self.stamp:
                continue
            try:
                apply(self.read(), started=True)
            except (OSError, ValueError, tomllib.TOMLDecodeError) as e:
                log.warning(
                    "config %s not reloaded, keeping the old values: %s", self.path, e
                )
