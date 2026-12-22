"""Settings: defaults < TOML file given with -c/--config < command-line flags.

The file is re-read whenever it changes. Values are looked up when they are used,
so a change applies from the next use on (next channel, next tracker round, next
request...) without restarting; only server.port and server.bind need a restart.
"""

import asyncio
import contextlib
import dataclasses
import ipaddress
import logging
import os
import re
import shlex
import sys
import threading
import tomllib
from dataclasses import dataclass, field
from typing import get_args, get_origin, get_type_hints

log = logging.getLogger("ace")


@dataclass
class Server:
    port: int = 0  # HTTP server port; 0: no server
    bind: str = "127.0.0.1"
    require_listed: bool = False  # 503 at once for channels missing from Ace's index
    idle_close: float = 30.0  # keep downloading this long after the last viewer leaves
    # reverse proxies (their IP) whose X-Forwarded-For / X-Forwarded-Proto are believed
    trusted_proxies: list[str] = field(default_factory=list)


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
    # seconds of video a viewer may have waiting before it's dropped: how long a
    # paused player lasts, besides what it holds itself
    viewer_backlog: float = 120.0
    # leave out stretches the emitter re-sends: the player goes on with what is
    # new (waiting for it, if not sent yet and the cushion runs out); false: pass
    # them on, only log them
    skip_repeats: bool = True
    # pieces the source made longer ago than this (by its clock and ours) are
    # not live video: not played (peers keeping an old stretch, a channel that
    # is off). Rests on the emitter's clock being right (the one measured was
    # within 0.1 s; the stamp isn't signed either). 0: no limit (also plays
    # when only peers in time shift are available)
    max_age: float = 600.0


@dataclass
class Peers:
    extra: list[str] = field(default_factory=list)  # "host:port" tried on every channel
    max_peers: int = 20  # established connections


@dataclass
class Trackers:
    extra: list[str] = field(default_factory=list)  # announced on every channel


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
    # true: drop duplicate streams with the same infohash (within each list and
    # across lists, in alphabetical order by list name); works with filter = false
    deduplicate: bool = True
    # where resolved ids are kept across restarts; "" is infohashes.json in the
    # state directory ($STATE_DIRECTORY or the per-user one), or memory only when
    # disk state is disabled
    cache_file: str = ""
    refresh_every: float = (
        600.0  # seconds between passes over the lists in the background
    )
    # fetch the transport file of every listed id, not only of the channels opened
    keep_transports: bool = True
    # built-in M3U built from Ace's public live index, served at
    # /ace/playlist/<index_name>.m3u ("" disables it); deduplicates last
    index_name: str = "index"
    # base URL for stream links in the index M3U ("" uses the request's host,
    # or http://127.0.0.1:<port>)
    index_base_url: str = ""


@dataclass
class Upload:
    enabled: bool = True  # serve the pieces we have to other peers
    # seconds of the latest pieces kept to serve, start_behind at least (they are in
    # memory for viewers anyway); 0: none. Memory: this times the bitrate
    keep: float = 30.0
    slots: int = 0  # peers allowed to download from us at once; 0: automatic
    max_rate: float = 0.0  # KB/s for all channels together; 0: no limit


@dataclass
class Log:
    level: str = "warning"  # warning, info or debug
    # channels to record for debugging, everything they do (docs/parones.md):
    # content ids or their start ("1a2b3c4d"), or "all". Read when a channel opens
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
    # true: also scrape and probe channels from Ace's public index not in lists
    include_index: bool = False


@dataclass
class Settings:
    server: Server = field(default_factory=Server)
    stream: Stream = field(default_factory=Stream)
    peers: Peers = field(default_factory=Peers)
    trackers: Trackers = field(default_factory=Trackers)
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


def backoff(n, base, cap):
    """Exponential backoff from base up to cap, safe for arbitrary failure counts."""
    return min(base * 2 ** min(max(0, n - 1), 20), cap)


def default_state_dir():
    """Directory for persistent state (peers.json, paces.json, transports/...):
    $STATE_DIRECTORY when set in the environment (systemd/Docker, or "" to
    disable disk state), else the per-user OS default."""
    if "STATE_DIRECTORY" in os.environ:
        # systemd separates several directories with ":"; os.pathsep is ";" on
        # Windows, whose paths have a ":" of their own (C:\...)
        return os.environ["STATE_DIRECTORY"].split(os.pathsep)[0] or None
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA")
        return os.path.join(base, "aceclient") if base else None
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/Application Support/aceclient")
    base = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return os.path.join(base, "aceclient")


def config_candidates():
    """The config.toml files tried, in order, when -c/--config is omitted: the
    one in $CONFIGURATION_DIRECTORY (set by systemd's ConfigurationDirectory=,
    and by the Docker image to /etc/aceclient), then the per-user one. The first
    that exists is read; none is ever created."""
    found = []
    if conf := os.environ.get("CONFIGURATION_DIRECTORY", "").split(os.pathsep)[0]:
        found.append(os.path.join(conf, "config.toml"))
    if user := default_config_path():
        found.append(user)
    return found


def default_config_path():
    """Per-user config.toml checked when -c/--config is omitted (read only if it
    already exists; never created automatically)."""
    if os.name == "nt":
        base = os.environ.get("APPDATA")
        return os.path.join(base, "aceclient", "config.toml") if base else None
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/Application Support/aceclient/config.toml")
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "aceclient", "config.toml")


def state_path(name):
    """A file in the state directory, or None when disk state is disabled."""
    state = default_state_dir()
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


RESTART_ONLY = {"server.port", "server.bind", "stream.player", "collect.db"}
LEVELS = {"warning": logging.WARNING, "info": logging.INFO, "debug": logging.DEBUG}


MAX_NUMBER = 1e9  # in seconds, 31 years: past it, a mistake, and sums overflow


def coerce(value, tp, name):
    if isinstance(value, int | float) and not abs(value) <= MAX_NUMBER:  # nan too
        raise ValueError(f"{name}: must be a number up to {MAX_NUMBER:.0f}")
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
INTERNAL = "now fixed in the code: an internal adjustment, not a choice"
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
    "stream.pace_span": INTERNAL,
    "stream.pace_window": INTERNAL,
    "stream.pace_wait": INTERNAL,
    "stream.stall_min": INTERNAL,
    "stream.reconnect_window": INTERNAL,
    "stream.reconnect_probe": INTERNAL,
    "stream.keyframe_wait": INTERNAL,
    "stream.max_start_bytes": INTERNAL,
    "stream.timestamp_gap": INTERNAL,
    "stream.av_apart": INTERNAL,
    "stream.repeat_memory": INTERNAL,
    "stream.stall_skip": INTERNAL,
    "stream.stall_resync": INTERNAL,
    "peers.connect_timeout": INTERNAL,
    "peers.handshake_timeout": INTERNAL,
    "peers.retry_after": INTERNAL,
    "peers.max_inflight": INTERNAL,
    "peers.request_timeout": INTERNAL,
    "peers.rate_window": INTERNAL,
    "peers.backlog": INTERNAL,
    "peers.min_pieces": INTERNAL,
    "peers.min_inflight": INTERNAL,
    "peers.urgent_factor": INTERNAL,
    "peers.urgent_min": INTERNAL,
    "peers.kick_slow": INTERNAL,
    "peers.rejoin_every": INTERNAL,
    "peers.max_retry_wait": INTERNAL,
    "peers.lagging": INTERNAL,
    "peers.lagging_back": INTERNAL,
    "peers.edge_outlier": INTERNAL,
    "peers.max_message": INTERNAL,
    "peers.max_bitfield": INTERNAL,
    "peers.min_ping_interval": INTERNAL,
    "peers.max_incoming_handshakes": INTERNAL,
    "peers.keepalive": INTERNAL,
    "peers.read_timeout": INTERNAL,
    "peers.max_connecting": INTERNAL,
    "peers.remember": INTERNAL,
    "peers.remember_channels": INTERNAL,
    "trackers.timeouts": INTERNAL,
    "trackers.no_peers_rounds": INTERNAL,
    "trackers.threads": INTERNAL,
    "trackers.interval": INTERNAL,
    "trackers.retry_interval": INTERNAL,
    "index.retry_after": INTERNAL,
    "index.ttl": INTERNAL,
    "vpn.mapping_lifetime": INTERNAL,
    "vpn.mapping_retry": INTERNAL,
    "playlists.workers": INTERNAL,
    "playlists.transport_every": INTERNAL,
    "playlists.unknown_retry": INTERNAL,
    "playlists.unknown_max_wait": INTERNAL,
    "playlists.outage_backoff": INTERNAL,
    "playlists.outage_max_wait": INTERNAL,
    "upload.max_requests": INTERNAL,
    "upload.rechoke_every": INTERNAL,
    "upload.optimistic_every": INTERNAL,
    "upload.min_rate": INTERNAL,
    "server.status_events": INTERNAL,
    "server.status_closed": INTERNAL,
    "server.status_refresh": INTERNAL,
    "server.status_gone": INTERNAL,
    "log.status_every": INTERNAL,
    "playlists.transport_max_wait": INTERNAL,
}


# renamed keys: the old name still works (with a warning); prune_config.py
# renames it in the file
RENAMED = {}


def parse(data, notices=None):
    """Settings from a dict shaped like the TOML file; unknown keys are errors,
    removed ones (REMOVED) are ignored with a warning."""

    def warn(msg):
        log.warning("config: %s", msg)
        if notices is not None:
            notices.append(msg)

    new = Settings()
    for section, values in data.items():
        sec = getattr(new, section, None)
        if sec is None and any(k.startswith(f"{section}.") for k in REMOVED):
            # a whole section that is gone: only removed keys may be in it
            for key in values if isinstance(values, dict) else ():
                if (gone := REMOVED.get(f"{section}.{key}")) is None:
                    raise ValueError(f"unknown key {section}.{key}")
                warn(f"{section}.{key} is no longer used ({gone})")
            continue
        if not dataclasses.is_dataclass(sec) or not isinstance(values, dict):
            raise ValueError(f"unknown section [{section}]")
        types = get_type_hints(type(sec))
        for key, value in values.items():
            if (new_name := RENAMED.get(f"{section}.{key}")) is not None:
                new_key = new_name.split(".", 1)[1]
                warn(f"{section}.{key} is now {new_name}")
                if new_key in values:  # both: the new name wins
                    continue
                key = new_key
            if (gone := REMOVED.get(f"{section}.{key}")) is not None:
                warn(f"{section}.{key} is no longer used ({gone})")
                continue
            if key not in types:
                raise ValueError(f"unknown key {section}.{key}")
            setattr(sec, key, coerce(value, types[key], f"{section}.{key}"))
    keep, behind = new.upload.keep, new.stream.start_behind
    if "keep" in data.get("upload", {}) and 0 < keep < behind:
        warn(
            f"upload.keep = {keep:g} is less than stream.start_behind: "
            f"{behind:g} s are kept, they are in memory anyway"
        )
    # "~" at the start of a path (a URL has none)
    new.log.record_dir = os.path.expanduser(new.log.record_dir)
    new.collect.db = os.path.expanduser(new.collect.db)
    lists = new.playlists
    lists.cache_file = os.path.expanduser(lists.cache_file)
    lists.sources = {k: os.path.expanduser(v) for k, v in lists.sources.items()}
    for e in new.log.record:
        if e != "all" and not re.fullmatch(r"[0-9a-fA-F]{1,40}", e):
            warn(
                f"log.record: {e!r} is ignored, it takes content ids "
                '(or their start) and "all"'
            )
    for url in new.trackers.extra:
        if not url.startswith(("udp://", "http://", "https://")):
            warn(f"trackers.extra: {url!r} is not a udp:// or http(s):// URL")
    for proxy in new.server.trusted_proxies:
        try:
            ipaddress.ip_address(proxy)
        except ValueError:
            warn(
                f"server.trusted_proxies: {proxy!r} is ignored, "
                "only single IPs are taken (no subnets or names)"
            )
    return validate(new)


def validate(s):
    """Rules across values; checked again once command-line flags are applied."""
    if not 0 <= s.server.port <= 65535:
        raise ValueError("server.port must be in 0..65535")
    if s.server.idle_close < 0:
        raise ValueError("server.idle_close must be >= 0")
    if s.stream.start_behind < 0 or s.stream.max_age < 0:
        raise ValueError("stream.start_behind and max_age must be >= 0")
    if min(s.stream.start_deadline, s.stream.dead_after, s.stream.viewer_backlog) <= 0:
        raise ValueError(
            "stream.start_deadline, dead_after and viewer_backlog must be > 0"
        )
    if os.name != "nt":  # Windows parses the command line itself
        try:
            shlex.split(s.stream.player)
        except ValueError as e:  # a quote left open
            raise ValueError(f"stream.player {s.stream.player!r}: {e}") from None
    if s.peers.max_peers <= 0:
        raise ValueError("peers.max_peers must be > 0")
    if not 0 <= s.vpn.listen_port <= 65535:
        raise ValueError("vpn.listen_port must be in 0..65535")
    if min(s.upload.keep, s.upload.slots, s.upload.max_rate) < 0:
        raise ValueError("upload.keep, slots and max_rate must be >= 0")
    if s.log.record_minutes <= 0:
        raise ValueError("log.record_minutes must be > 0")
    if s.log.level not in LEVELS:
        raise ValueError(f"log.level must be one of {', '.join(LEVELS)}")
    if s.vpn.source:
        try:
            ipaddress.ip_address(s.vpn.source)
        except ValueError:
            raise ValueError(
                "vpn.source must be the tunnel's local IP (not its name), "
                f"got {s.vpn.source!r}"
            ) from None
    if s.vpn.port_forwarding and not s.vpn.source:
        raise ValueError("vpn.port_forwarding needs vpn.source (the tunnel address)")
    if s.playlists.refresh_every <= 0:
        raise ValueError("playlists.refresh_every must be > 0")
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
    if s.playlists.index_base_url and not s.playlists.index_base_url.startswith(
        ("http://", "https://")
    ):
        raise ValueError("playlists.index_base_url must be an http(s) URL")
    c = s.collect
    if min(c.every, c.scrape_every) <= 0:
        raise ValueError("collect.every and scrape_every must be > 0")
    for p in s.peers.extra:
        host, sep, port_s = p.rpartition(":")
        if (
            not sep
            or not host
            or (host.startswith("[") != host.endswith("]"))
            or (":" in host and not host.startswith("["))
            or not port_s.isdigit()
            or not 1 <= int(port_s) <= 65535
        ):
            raise ValueError(f"peers must be HOST:PORT (port 1..65535), got {p!r}")
    return s


# called with {key: (old, new)} after a change to the settings file is applied:
# recordings and collect keep what was in use when (record.py, collect.py)
listeners = []
# zero-arg predicates returning True when DEBUG log records are still needed
# (e.g. an already-open recording after log.record is cleared in config.toml)
debug_needed = []
# active warnings from the loaded config (removed/renamed keys) and any reload error
warnings: list[str] = []
reload_error: str | None = None


def status_warnings():
    """Active configuration warnings to display in /status."""
    out = list(warnings)
    if reload_error:
        out.append(reload_error)
    return out


def flat(s):
    return {
        f"{name}.{k}": v for name, sec in vars(s).items() for k, v in vars(sec).items()
    }


def apply(new, started, notices=None):
    """Copy new values into cfg in place, logging what changed."""
    global reload_error
    old = flat(cfg)
    for name, sec in vars(new).items():
        for k, v in vars(sec).items():
            setattr(getattr(cfg, name), k, v)
    if notices is not None:
        warnings[:] = notices
        reload_error = None
    # info lines are always made, for each channel's /status; the log itself
    # only shows log.level and up
    level = LEVELS[cfg.log.level]
    root = logging.getLogger()
    # and debug ones too while recording (configured or already open), for recordings
    need_debug = bool(cfg.log.record) or any(fn() for fn in debug_needed)
    root.setLevel(min(level, logging.DEBUG if need_debug else logging.INFO))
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
        self.notices: list[str] = []

    def read(self):
        st = os.stat(self.path)
        with open(self.path, "rb") as f:
            text = f.read().decode("utf-8-sig")  # Windows editors may add a BOM
        # only once read: a file in use by its editor is tried again
        self.stamp = (st.st_mtime_ns, st.st_size)
        notices: list[str] = []
        new = parse(tomllib.loads(text), notices)
        self.override(new)
        validated = validate(new)
        self.notices = notices
        return validated

    async def watch(self, every=1.0):
        # polling a stat() is enough here: it needs no dependency and also sees
        # editors that replace the file and bind mounts where inotify is silent
        global reload_error
        while True:
            await asyncio.sleep(every)
            try:
                st = await asyncio.to_thread(os.stat, self.path)
            except OSError:
                continue  # being replaced, or gone: keep the current values
            if (st.st_mtime_ns, st.st_size) == self.stamp:
                continue
            try:
                new = await asyncio.to_thread(self.read)
                apply(new, started=True, notices=self.notices)
            except (OSError, ValueError, tomllib.TOMLDecodeError) as e:
                msg = f"{self.path} not reloaded, keeping the old values: {e}"
                if msg != reload_error:  # said once, however many tries
                    log.warning("config %s", msg)
                reload_error = msg
