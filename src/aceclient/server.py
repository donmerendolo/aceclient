"""Engine-like HTTP server: /ace/getstream?id=<content_id>."""

import asyncio
import json
import logging
import re
import time
import urllib.error
import urllib.parse

from . import status
from .channel import Channel
from .config import cfg
from .playlist import playlist
from .swarm import ChannelDead
from .transport import content_id

log = logging.getLogger("ace")

STATUS_PATHS = ("/status", "/status.json", "/status/status.json")
HEAD_TIMEOUT = 10.0  # seconds a client has to send its request line and headers
OK_VIDEO = b"HTTP/1.1 200 OK\r\nContent-Type: video/mp2t\r\nConnection: close\r\n\r\n"


class Request:
    """One HTTP connection, and what to log about it when it ends."""

    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer
        host, port = writer.get_extra_info("peername")[:2]
        self.client = f"{host}:{port}"
        self.t0 = time.monotonic()
        self.sent = 0  # bytes of body sent
        self.outcome = "error"
        self.cid = None  # the channel it asked for, once known
        self.level = logging.INFO  # of its log lines

    async def send(self, data):
        self.writer.write(data)
        await self.writer.drain()

    async def status(self, line, outcome):
        """Answer with an empty body, e.g. status(b"404 Not Found", "why")."""
        self.outcome = outcome
        await self.send(b"HTTP/1.1 " + line + b"\r\nContent-Length: 0\r\n\r\n")

    async def head(self):
        """(method, split URL) of the request line."""
        # a client that never finishes its request must not hold a connection forever
        head = await asyncio.wait_for(self.reader.readuntil(b"\r\n\r\n"), HEAD_TIMEOUT)
        request = head.decode(errors="replace")
        method, target = request.split()[:2]
        url = urllib.parse.urlsplit(target)
        if url.path.rstrip("/") in STATUS_PATHS:
            # the status page asks every few seconds: not news, out of the log
            self.level = logging.DEBUG
        log.log(self.level, "%s %s %s", self.client, method, target)
        return method, url


class Server:
    """With a fixed channel any path plays it; otherwise it mimics the engine:
    /ace/getstream?id=<content_id>, and /ace/playlist/<name>.m3u."""

    def __init__(self, fixed=None):
        self.fixed = fixed
        self.channels = {}  # content_id -> task resolving to a Channel
        self.reapers = set()  # keeps close_if_idle tasks alive until they run

    async def handle(self, reader, writer):
        r = Request(reader, writer)
        try:
            method, url = await r.head()
            if url.path.startswith("/ace/playlist/"):
                return await self.playlist(r, method, url)
            if url.path.rstrip("/") in STATUS_PATHS:
                return await self.status(r, method, url)
            chan = self.fixed or await self.channel_for(r, url)
            if chan:
                await self.stream(r, method, chan)
        except (
            ConnectionError,
            OSError,
            ValueError,
            asyncio.IncompleteReadError,
            asyncio.LimitOverrunError,
        ) as e:
            r.outcome = f"{r.outcome} ({e!r})"
        finally:
            writer.close()
            log.log(
                r.level,
                "%s: done after %.1fs, %d bytes sent: %s",
                r.client,
                time.monotonic() - r.t0,
                r.sent,
                r.outcome,
            )
            if r.cid:
                task = asyncio.create_task(self.close_if_idle(r.cid))
                self.reapers.add(task)
                task.add_done_callback(self.reapers.discard)

    async def playlist(self, r, method, url):
        name = url.path.removeprefix("/ace/playlist/").removesuffix(".m3u")
        try:
            body = await asyncio.to_thread(playlist, name)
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

    async def status(self, r, method, url):
        """/status: a page with what the open channels are doing; /status.json:
        the same, as data (the page asks for it every few seconds)."""
        if url.path.endswith(".json"):
            data, kind = json.dumps(status.view()).encode(), b"application/json"
        else:
            data, kind = status.page().encode(), b"text/html; charset=utf-8"
        r.sent, r.outcome = len(data), "status"
        await r.send(
            b"HTTP/1.1 200 OK\r\nContent-Type: " + kind + b"\r\nCache-Control: no-store"
            b"\r\nContent-Length: %d\r\nConnection: close\r\n\r\n"
            % len(data)
            + (b"" if method == "HEAD" else data)
        )

    async def channel_for(self, r, url):
        """The channel the URL asks for, opened if need be; None if it was
        answered with an error instead."""
        q = urllib.parse.parse_qs(url.query)
        given = (q.get("id") or q.get("content_id") or [None])[0] or next(
            iter(re.findall(r"[0-9a-fA-F]{40}", url.path)), None
        )
        if not given:
            return await r.status(b"404 Not Found", "404, no content id in the URL")
        # only content ids: anything else would be fetched or opened as a URL or a
        # local file on behalf of whoever can reach this server
        cid = r.cid = content_id(given)
        if not cid:
            return await r.status(
                b"400 Bad Request", f"400, not a content id: {given[:60]!r}"
            )
        old = self.channels.get(cid)
        if (
            old is None
            or (old.done() and old.exception())
            or (old.done() and old.result().task.done())  # died: start over
        ):
            self.channels[cid] = asyncio.create_task(
                Channel.open(cid, cfg.server.require_listed)
            )
        task = self.channels[cid]
        try:
            return await asyncio.shield(task)
        except Exception as e:  # noqa: BLE001 - reported to the HTTP client
            if self.channels.get(cid) is task:
                del self.channels[cid]  # the next request tries again
            log.warning("cannot open %s: %s", cid, e)
            dead = isinstance(e, ChannelDead)
            return await r.status(
                b"503 Service Unavailable" if dead else b"502 Bad Gateway",
                f"cannot open: {e}",
            )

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
            await r.send(data)
            r.sent += len(data)

        # stop as soon as the client hangs up, even if no data is flowing
        # (a stalled channel never writes, so a dead socket would go unnoticed)
        async def hung_up():
            while await r.reader.read(1 << 16):
                pass

        tasks = [
            asyncio.create_task(chan.out.consume(send_video)),
            asyncio.create_task(hung_up()),
        ]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in tasks:
                t.cancel()
        r.outcome = "client hung up" if tasks[1] in done else "stream ended"
        if not answered:  # channel died before any video
            if tasks[1] not in done:
                r.outcome = "503, no video"
            return await r.send(
                b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\n\r\n"
            )
        for t in done:
            t.result()

    async def close_if_idle(self, cid):
        await asyncio.sleep(cfg.server.idle_close)
        task = self.channels.get(cid)
        if (
            task
            and task.done()
            and not task.exception()
            and not task.result().out.queues
        ):
            log.warning("closing idle channel %s", cid)
            task.result().task.cancel()
            del self.channels[cid]


async def serve_http(fixed=None):
    server = Server(fixed)
    host, port = cfg.server.bind, cfg.server.port
    listening = await asyncio.start_server(server.handle, host, port)
    log.warning(
        "serving on http://%s:%d/%s",
        host,
        port,
        "" if fixed else "ace/getstream?id=<content_id>",
    )
    await listening.serve_forever()
