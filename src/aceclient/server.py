"""Engine-like HTTP server: /ace/getstream?id=<content_id>, with the engine's
playback sessions (docs/protocolo.md, "La API HTTP del engine")."""

import asyncio
import contextlib
import ipaddress
import json
import logging
import re
import secrets
import time
import urllib.error
import urllib.parse

from . import stats, status, web
from .channel import Channel
from .config import cfg
from .metadata import valid_infohash
from .net import hostport
from .pace import rate
from .playlist import index_playlist, playlist
from .swarm import ChannelDead, Phase
from .transport import CID_RE, content_id

log = logging.getLogger("ace")

# /status.json is what /live.json was called: an alias, not a redirect, for the
# scripts and healthchecks that ask for it without following any
LIVE_PATHS = (
    "/live",
    "/live.json",
    "/live/live.json",
    "/status.json",
    "/status/status.json",
)
# what /live was called -> where it is, relative: right behind a proxy's sub-path too
OLD_LIVE = {"/status": b"live", "/status/": b"../live"}
STATS_PATHS = ("/stats", "/stats.json", "/stats/stats.json")
HEAD_TIMEOUT = 10.0  # seconds a client has to send its request line and headers
PLAYBACK_WAIT = 10.0  # seconds to follow getstream's redirect or JSON playback URL
# seconds a write may block on a client that reads nothing (not video's: a
# viewer has stream.viewer_backlog, see Output)
WRITE_TIMEOUT = 30.0
MAX_CONNECTIONS = 128  # concurrent HTTP connections accepted at most
HTML = b"text/html; charset=utf-8"
OK_VIDEO = b"HTTP/1.1 200 OK\r\nContent-Type: video/mp2t\r\nConnection: close\r\n\r\n"
MAX_SESSIONS = 256  # sessions kept; past it, the oldest one nobody reads goes
MAX_PID = 64  # characters of a pid
LIVE_WITHIN = 20  # seconds behind the live edge still counted as live (livepos)
SESSION_PATH = re.compile(r"/ace/(r|stat|cmd)/([0-9a-f]{40})/([0-9a-f]{32})/?")
HOST_RE = re.compile(r"^[A-Za-z0-9._-]+(:\d{1,5})?$|^\[[0-9a-fA-F:]+\](:\d{1,5})?$")


def _norm_ip(text):
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return None
    return getattr(ip, "ipv4_mapped", None) or ip


def _ready_channel(task, alive=False):
    """Return the Channel of a finished open-task without error, else None."""
    if not task or not task.done() or task.cancelled() or task.exception():
        return None
    chan = task.result()
    return None if alive and chan.task.done() else chan


class Session:
    """A client's handle on a channel, as the engine hands them out: getstream
    gives one, /ace/r plays it, /ace/stat describes it, /ace/cmd stops it. Unlike
    the engine's, any number of them (and of readers) share a channel."""

    def __init__(self, cid, infohash, pid):
        self.id = secrets.token_hex(16)  # unguessable: it is all /ace/cmd asks for
        self.cid, self.infohash, self.pid = cid, infohash, pid
        self.readers = set()  # the Requests playing it: stop closes them
        self.play_by = 0.0  # monotonic deadline for a player handed a new URL


class Request:
    """One HTTP connection, and what to log about it when it ends."""

    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer
        peername = writer.get_extra_info("peername")
        self.peer_host = peername[0] if peername else None
        self.client = hostport(peername) if peername else "?:0"
        self.t0 = time.monotonic()
        self.sent = 0  # bytes of body sent
        self.outcome = "error"
        self.channel = None  # the shared channel, once opened
        self.level = logging.INFO  # of its log lines
        self.host = None  # its Host header, for the URLs it is given
        self.scheme = "http"  # of those URLs: https behind a proxy that says so
        self.stopped = asyncio.Event()  # its session was stopped: hang up

    async def send(self, data):
        self.writer.write(data)
        await asyncio.wait_for(self.writer.drain(), WRITE_TIMEOUT)

    async def status(self, line, outcome, headers=b""):
        """Answer with an empty body, e.g. status(b"404 Not Found", "why")."""
        self.outcome = outcome
        await self.send(
            b"HTTP/1.1 " + line + b"\r\n" + headers + b"Content-Length: 0\r\n\r\n"
        )

    async def page(self, method, kind, data, outcome):
        """Answer with a page, or its data: never from a cache."""
        self.sent, self.outcome = len(data), outcome
        await self.send(
            b"HTTP/1.1 200 OK\r\nContent-Type: " + kind + b"\r\nCache-Control: no-store"
            b"\r\nContent-Length: %d\r\nConnection: close\r\n\r\n"
            % len(data)
            + (b"" if method == "HEAD" else data)
        )

    async def json(self, response, error=None):
        """The engine's answer: {"response": ..., "error": ...}, always a 200."""
        data = json.dumps({"response": response, "error": error}).encode()
        self.sent, self.outcome = len(data), error or "json"
        await self.send(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
            b"Cache-Control: no-store\r\nContent-Length: %d\r\n"
            b"Connection: close\r\n\r\n" % len(data) + data
        )

    async def head(self):
        """(method, split URL) of the request line."""
        # a client that never finishes its request must not hold a connection forever
        head = await asyncio.wait_for(self.reader.readuntil(b"\r\n\r\n"), HEAD_TIMEOUT)
        request = head.decode(errors="replace")
        method, target = request.split()[:2]
        headers = {
            k.strip().lower(): v.strip()
            for k, _, v in (line.partition(":") for line in request.split("\r\n")[1:])
        }
        host = headers.get("host", "")
        self.host = host if HOST_RE.fullmatch(host) else None
        self.proxied(headers)
        url = urllib.parse.urlsplit(target)
        path = url.path.rstrip("/")
        if (
            path in LIVE_PATHS + STATS_PATHS
            or url.path in OLD_LIVE
            or path.startswith("/ace/stat/")
        ):
            # these pages, and proxies, ask every few seconds: not news
            self.level = logging.DEBUG
        log.log(self.level, "%s %s %s", self.client, method, target)
        return method, url

    def proxied(self, headers):
        """Behind a proxy in server.trusted_proxies, the client is the one it
        says (the last address of X-Forwarded-For: the one it added), and so is
        the scheme. From anyone else these headers are ignored: anyone can send
        them."""
        if not self.peer_host or not cfg.server.trusted_proxies:
            return
        peer_ip = _norm_ip(self.peer_host)
        trusted = {
            ip for p in cfg.server.trusted_proxies if (ip := _norm_ip(p)) is not None
        }
        if peer_ip is None or peer_ip not in trusted:
            return
        last = headers.get("x-forwarded-for", "").rpartition(",")[2].strip()
        with contextlib.suppress(ValueError):
            self.client = f"{ipaddress.ip_address(last)} (via {peer_ip})"
        if headers.get("x-forwarded-proto", "").lower() in ("http", "https"):
            self.scheme = headers["x-forwarded-proto"].lower()


class Server:
    """With a fixed channel any path plays it; otherwise it mimics the engine:
    /ace/getstream?id=<content_id>, and /ace/playlist/<name>.m3u."""

    def __init__(self, fixed=None):
        self.fixed = fixed
        self.channels = {}  # content_id -> task resolving to a Channel
        self.reapers = {}  # swarm task -> single pending close_if_idle task
        self.sessions = {}  # session id -> Session, oldest first
        self.connections = 0

    def cancel_reap(self, chan):
        if old := self.reapers.pop(chan.task, None):
            old.cancel()

    def schedule_reap(self, chan):
        """One idle timer for all content ids and the infohash of this channel."""
        self.cancel_reap(chan)
        if chan.out.queues:
            return
        key = chan.task
        task = asyncio.create_task(self.close_if_idle(chan))
        self.reapers[key] = task
        task.add_done_callback(
            lambda t: (
                self.reapers.pop(key, None) if self.reapers.get(key) is t else None
            )
        )

    async def handle(self, reader, writer):
        if self.connections >= MAX_CONNECTIONS:
            writer.close()
            return
        self.connections += 1
        r = Request(reader, writer)
        try:
            method, url = await r.head()
            if url.path.startswith("/ace/playlist/"):
                return await self.playlist(r, method, url)
            if url.path.rstrip("/") in LIVE_PATHS:
                return await self.live(r, method, url)
            if to := OLD_LIVE.get(url.path):
                return await r.status(
                    b"302 Found", "302 to /live", b"Location: %s\r\n" % to
                )
            if url.path.rstrip("/") in STATS_PATHS:
                return await self.stats(r, method, url)
            if self.fixed:
                return await self.stream(r, method, self.fixed)
            if url.path == "/":  # relative: right behind a proxy's sub-path too
                return await r.status(
                    b"302 Found", "302 to /live", b"Location: live\r\n"
                )
            if m := SESSION_PATH.fullmatch(url.path):
                return await self.session(r, method, url, *m.groups())
            await self.getstream(r, url)
        except (
            ConnectionError,
            OSError,
            TimeoutError,
            ValueError,
            asyncio.IncompleteReadError,
            asyncio.LimitOverrunError,
        ) as e:
            r.outcome = f"{r.outcome} ({e!r})"
        finally:
            self.connections -= 1
            writer.close()
            log.log(
                r.level,
                "%s: done after %.1fs, %d bytes sent: %s",
                r.client,
                time.monotonic() - r.t0,
                r.sent,
                r.outcome,
            )
            # cancelled: the server is shutting down, no channel to close later
            if r.channel is not None and not asyncio.current_task().cancelling():
                self.schedule_reap(r.channel)

    async def playlist(self, r, method, url):
        name = urllib.parse.unquote(url.path)  # spaces, accents
        name = name.removeprefix("/ace/playlist/").removesuffix(".m3u")
        idx_name = cfg.playlists.index_name.removesuffix(".m3u")
        try:
            if idx_name and name == idx_name and name not in cfg.playlists.sources:
                base = (
                    cfg.playlists.index_base_url.rstrip("/")
                    if cfg.playlists.index_base_url
                    else f"{r.scheme}://{r.host or f'127.0.0.1:{cfg.server.port}'}"
                )
                q = urllib.parse.parse_qs(url.query)
                body = await asyncio.to_thread(
                    index_playlist, base, q, deduplicate=cfg.playlists.deduplicate
                )
                if body is None:
                    return await r.status(
                        b"502 Bad Gateway",
                        f"502, playlist {name}: Ace's index unavailable",
                    )
            else:
                body = await asyncio.to_thread(playlist, name)
        except ValueError as e:
            return await r.status(b"400 Bad Request", f"400, playlist {name}: {e}")
        except urllib.error.HTTPError as e:
            if e.code == 404:  # a name the pattern made, and the source lacks
                body = None
            else:
                return await r.status(
                    b"502 Bad Gateway", f"502, playlist {name}: {e!r}"
                )
        except Exception as e:  # noqa: BLE001 - reported to the HTTP client
            return await r.status(b"502 Bad Gateway", f"502, playlist {name}: {e!r}")
        if body is None:
            return await r.status(b"404 Not Found", f"404, no playlist {name[:80]!r}")
        data = body.encode()
        r.sent, r.outcome = len(data), f"playlist {name}"
        await r.send(
            b"HTTP/1.1 200 OK\r\nContent-Type: audio/x-mpegurl; charset=utf-8\r\n"
            b"Content-Length: %d\r\nConnection: close\r\n\r\n"
            % len(data)
            + (b"" if method == "HEAD" else data)
        )

    async def live(self, r, method, url):
        """/live: a page with what the open channels are doing; /live.json:
        the same, as data (the page asks for it every few seconds)."""
        if url.path.rstrip("/").endswith(".json"):
            q = dict(urllib.parse.parse_qsl(url.query))
            try:
                after = int(q.get("after", ""))
            except ValueError:
                after = None
            data = json.dumps(status.view(after, q.get("boot"))).encode()
            kind = b"application/json"
        else:
            data, kind = status.page().encode(), HTML
        await r.page(method, kind, data, "live")

    async def stats(self, r, method, url):
        """/stats: a page with what is kept in stats.json, of all channels together
        and of each; /stats.json: the same, as data."""
        if url.path.rstrip("/").endswith(".json"):
            snap = status.stats_view()
            # in a thread: there may be up to stats.MAX_CHANNELS
            data = await asyncio.to_thread(lambda: json.dumps(snap).encode())
            kind = b"application/json"
        else:
            data, kind = web.render("stats").encode(), HTML
        await r.page(method, kind, data, "stats")

    async def getstream(self, r, url):
        """/ace/getstream?id=<content_id>[&pid=...][&format=json] or
        ?infohash=<infohash>: a playback session on that channel, opened if need
        be, given as a redirect to its stream or, with format=json, as the
        engine's URLs for it."""
        q = urllib.parse.parse_qs(url.query)
        as_json = q.get("format", [""])[0] == "json"
        ih_given = (q.get("infohash") or [None])[0]
        given = (q.get("id") or q.get("content_id") or [None])[0] or (
            m.group(0) if (m := CID_RE.search(url.path)) else None
        )
        pid = q.get("pid", q.get("sid", [""]))[0]
        if not given and ih_given is None:
            if as_json:
                return await r.json(None, "missing content descriptor")
            return await r.status(b"404 Not Found", "404, no content id in the URL")
        # only content ids or 40-hex infohashes: anything else would be fetched
        # or opened as a URL or a local file on behalf of whoever can reach this server
        if given:
            key = content_id(given)
            bad_what = f"not a content id: {given[:60]!r}"
        else:
            ih = valid_infohash(ih_given)
            key = f"infohash:{ih}" if ih else None
            bad_what = f"not an infohash: {ih_given[:60]!r}"
        if not key or len(pid) > MAX_PID:
            if as_json:
                return await r.json(None, "failed to load content")
            what = bad_what if not key else "pid too long"
            return await r.status(b"400 Bad Request", f"400, {what}")
        try:
            r.channel = chan = await self.channel(key)
        except Exception as e:  # noqa: BLE001 - reported to the HTTP client
            if as_json:
                log.warning("cannot open %s: %s", key, e)
                return await r.json(None, "failed to load content")
            return await cannot_open(r, key, e)
        s = self.session_for(key, chan.t.infohash.hex(), pid)
        s.play_by = time.monotonic() + PLAYBACK_WAIT
        bind = f"[{cfg.server.bind}]" if ":" in cfg.server.bind else cfg.server.bind
        base = f"{r.scheme}://{r.host or f'{bind}:{cfg.server.port}'}/ace"
        where = f"{s.infohash}/{s.id}"
        if as_json:
            return await r.json(
                {
                    "infohash": s.infohash,
                    "playback_session_id": s.id,
                    "playback_url": f"{base}/r/{where}",
                    "stat_url": f"{base}/stat/{where}",
                    "command_url": f"{base}/cmd/{where}",
                    "is_live": 1,
                    "is_encrypted": 0,
                    "client_session_id": -1,
                }
            )
        await r.status(
            b"302 Found",
            f"302 to session {s.id[:8]}",
            b"Location: /ace/r/%s\r\n" % where.encode(),
        )

    def session_for(self, cid, infohash, pid):
        """The pid's session on that channel, or a new one: a non-empty pid that
        asks again (the same player reconnecting) keeps its URLs, as with the engine.
        Requests without a pid always get their own unguessable session."""
        if pid:
            for existing in self.sessions.values():
                if existing.cid == cid and existing.pid == pid:
                    return existing
        if len(self.sessions) >= MAX_SESSIONS:
            idle = next((k for k, v in self.sessions.items() if not v.readers), None)
            evicted = self.sessions.pop(idle or next(iter(self.sessions)))
            for reader in evicted.readers:
                reader.stopped.set()
        s = Session(cid, infohash, pid)
        self.sessions[s.id] = s
        return s

    async def session(self, r, method, url, what, infohash, sid):
        """/ace/r, /ace/stat and /ace/cmd of a session."""
        s = self.sessions.get(sid)
        if s is None or s.infohash != infohash:
            if what == "r":
                return await r.status(b"404 Not Found", "404, unknown session")
            return await r.json(None, "unknown playback session id")
        if what == "cmd":
            method_ = urllib.parse.parse_qs(url.query).get("method", [""])[0]
            if method_ != "stop":
                return await r.json(None, f"unknown method: {method_[:40]}")
            del self.sessions[sid]
            if s.play_by:
                r.channel = _ready_channel(self.channels.get(s.cid))
            for reader in s.readers:
                reader.stopped.set()
            log.info("session %s stopped", sid[:8])
            return await r.json("ok")
        if what == "stat":
            chan = _ready_channel(self.channels.get(s.cid))
            swarm = chan and (getattr(chan, "swarm", None) or chan.record.swarm)
            return await r.json(stat(swarm, s) if swarm else {})
        try:
            r.channel = chan = await self.channel(s.cid)
        except Exception as e:  # noqa: BLE001 - reported to the HTTP client
            return await cannot_open(r, s.cid, e)
        if method != "HEAD":
            s.play_by = 0.0
        s.readers.add(r)
        try:
            await self.stream(r, method, chan)
        finally:
            s.readers.discard(r)

    async def channel(self, cid):
        """The open channel of that content id, opened if need be (raises if it
        can't be)."""
        old = self.channels.get(cid)
        if old is None or (old.done() and _ready_channel(old, alive=True) is None):
            self.channels[cid] = asyncio.create_task(
                Channel.open(cid, cfg.server.require_listed, self.open_one)
            )
        task = self.channels[cid]
        try:
            chan = await asyncio.shield(task)
            self.cancel_reap(chan)
            return chan
        except Exception:
            if self.channels.get(cid) is task:
                del self.channels[cid]  # the next request tries again
            raise

    def open_one(self, infohash):
        """The open channel of that infohash (under another content id), if any."""
        for task in self.channels.values():
            chan = _ready_channel(task, alive=True)
            if chan is not None and chan.t.infohash == infohash:
                # Claim it before the caller waiting on Channel.open wakes up:
                # an idle timer can otherwise close it between the two tasks.
                self.cancel_reap(chan)
                return chan
        return None

    async def stream(self, r, method, chan):
        if method == "HEAD":
            r.outcome = "HEAD"
            return await r.send(OK_VIDEO)
        # the 200 goes out with the first video, so a channel that dies before
        # producing any gets a 503 and players/Dispatcharr can fail over at once
        answered = False

        async def send_video(data):
            nonlocal answered
            if not answered:
                answered = True
                log.info("%s: 200 after %.1fs", r.client, time.monotonic() - r.t0)
                await r.send(OK_VIDEO)
            r.writer.write(data)
            await r.writer.drain()  # as long as Output keeps this viewer
            r.sent += len(data)

        # stop as soon as the client hangs up, even if no data is flowing
        # (a stalled channel never writes, so a dead socket would go unnoticed)
        async def hung_up():
            while await r.reader.read(1 << 16):
                pass

        tasks = [
            asyncio.create_task(chan.out.consume(send_video)),
            asyncio.create_task(hung_up()),
            asyncio.create_task(r.stopped.wait()),  # its session was stopped
        ]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        r.outcome = (
            "client hung up"
            if tasks[1] in done
            else "session stopped"
            if tasks[2] in done
            else "stream ended"
        )
        if not answered:  # channel died or session stopped before any video
            for t in done:  # retrieve exceptions so asyncio does not warn
                if not t.cancelled():
                    t.exception()
            if tasks[1] in done:  # the client hung up: don't write to a closed socket
                return
            if tasks[0] in done:
                r.outcome = "503, no video"
            return await r.send(
                b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\n\r\n"
            )
        for t in done:
            t.result()

    async def close(self):
        """Cancel idle reapers, close open channels/sessions, and await cleanup."""
        tasks = list(self.reapers.values())
        self.reapers.clear()
        for s in self.sessions.values():
            for reader in s.readers:
                reader.stopped.set()
        self.sessions.clear()
        chans = {}
        for task in self.channels.values():
            if chan := _ready_channel(task):
                chans[id(chan)] = chan
            elif not task.done():
                tasks.append(task)
        self.channels.clear()
        if self.fixed is not None:
            chans[id(self.fixed)] = self.fixed
        for chan in chans.values():
            chan.out.close()
            if not chan.task.done():
                tasks.append(chan.task)
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def close_if_idle(self, chan):
        # A player between getstream and its video URL has not left. Give each
        # pending session time to arrive even if another viewer leaves meanwhile.
        now = time.monotonic()
        deadline = now + cfg.server.idle_close
        for s in self.sessions.values():
            if (
                s.play_by > deadline
                and _ready_channel(self.channels.get(s.cid)) is chan
            ):
                deadline = s.play_by
        await asyncio.sleep(deadline - now)
        if chan.out.queues:
            return
        ids = {c for c, t in self.channels.items() if _ready_channel(t) is chan}
        if not ids:  # already closed or reopened
            return
        log.warning("closing idle channel %s", min(ids))
        chan.task.cancel()
        for c in ids:
            del self.channels[c]
        for sid in [k for k, s in self.sessions.items() if s.cid in ids]:
            del self.sessions[sid]  # the engine's sessions end with their channel


async def cannot_open(r, cid, e):
    """A channel that can't be opened: 503 if it is dead (players and Dispatcharr
    try another source), 502 if what failed is on the way to it."""
    log.warning("cannot open %s: %s", cid, e)
    dead = isinstance(e, ChannelDead)
    return await r.status(
        b"503 Service Unavailable" if dead else b"502 Bad Gateway",
        f"cannot open: {e}",
    )


def stat(swarm, s):
    """A session's /ace/stat, in the engine's names, units and types (livepos
    holds numbers as strings, as the engine's does). The figures are the
    channel's: every session on it shares them."""
    if hasattr(swarm, "connected") and hasattr(swarm, "rates"):
        peers = sum(p.since is not None for p in swarm.connected.values())
        down, up = rate(swarm.rates), swarm.upload.rate()
    else:
        st = swarm.status(time.monotonic())
        peers, down, up = len(st["peers"]), st["down"], st["up"]
    made, newest, nxt = swarm.pace.made, swarm.newest, swarm.pieces.next
    d = {
        "status": "dl" if swarm.phase in (Phase.PLAYING, Phase.STALLED) else "prebuf",
        "peers": peers,
        "speed_down": down // 1000,
        "speed_up": up // 1000,
        "downloaded": swarm.pieces.received,
        "uploaded": swarm.upload.uploaded,
        "total_progress": 0,
        "infohash": s.infohash,
        "playback_session_id": s.id,
        "is_live": 1,
        "is_encrypted": 0,
        "client_session_id": -1,
    }
    pos = swarm.made_out  # when the source made what went out last
    last = (made.get(newest) if newest is not None else None) or pos
    if pos and last:
        first = int(min(made.values(), default=pos))
        d["livepos"] = {
            k: str(v)
            for k, v in {
                "pos": int(pos),
                "last": int(last),
                "live_first": first,
                "live_last": int(last),
                "first_ts": first,
                "last_ts": int(last),
                "is_live": int(last - pos <= LIVE_WITHIN),
                "buffer_pieces": max(0, newest + 1 - nxt) if nxt is not None else 0,
            }.items()
        }
    return d


async def serve_http(fixed=None):
    await asyncio.to_thread(stats.load)  # not on the event loop: a slow disk
    server = Server(fixed)
    host, port = cfg.server.bind, cfg.server.port
    try:
        listening = await asyncio.start_server(server.handle, host, port)
    except (OSError, UnicodeError) as e:  # port in use, not an address of ours
        raise SystemExit(f"aceclient: cannot serve on {host}:{port}: {e}") from None
    log.warning(
        "serving on http://%s:%d/%s",
        host,
        port,
        "" if fixed else "ace/getstream?id=<content_id>",
    )
    try:
        await asyncio.Future()
    finally:
        listening.close()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(server.close(), 2.0)
        if hasattr(listening, "close_clients"):
            listening.close_clients()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(listening.wait_closed(), 2.0)
