"""Engine-like HTTP server: /ace/getstream?id=<content_id>."""

import asyncio
import logging
import re
import time
import urllib.parse

from .channel import Channel
from .config import cfg
from .playlist import playlist
from .swarm import ChannelDead
from .transport import content_id

log = logging.getLogger("ace")


async def serve_http(fixed=None):
    """With a fixed channel any path plays it; otherwise mimics the engine: /ace/getstream?id=<content_id>."""
    channels = {}  # content_id -> task resolving to a Channel
    reapers = set()  # keeps close_if_idle tasks alive until they run

    async def close_if_idle(cid):
        await asyncio.sleep(cfg.server.idle_close)
        task = channels.get(cid)
        if (
            task
            and task.done()
            and not task.exception()
            and not task.result().out.queues
        ):
            log.warning("closing idle channel %s", cid)
            task.result().task.cancel()
            del channels[cid]

    async def handle(reader, writer):
        async def send(data):
            writer.write(data)
            await writer.drain()

        cid = None
        host_, port_ = writer.get_extra_info("peername")[:2]
        client = f"{host_}:{port_}"
        t0 = time.monotonic()
        sent = 0
        outcome = "error"
        try:
            request = (await reader.readuntil(b"\r\n\r\n")).decode(errors="replace")
            method, target = request.split()[:2]
            log.info("%s %s %s", client, method, target)
            url = urllib.parse.urlsplit(target)
            if url.path.startswith("/ace/playlist/"):
                name = url.path.removeprefix("/ace/playlist/").removesuffix(".m3u")
                try:
                    body = await asyncio.to_thread(playlist, name)
                except Exception as e:  # noqa: BLE001 - reported to the HTTP client
                    outcome = f"502, playlist {name}: {e!r}"
                    return await send(
                        b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n"
                    )
                if body is None:
                    outcome = f"404, no playlist {name!r} in the config"
                    return await send(
                        b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n"
                    )
                data = body.encode()
                sent, outcome = len(data), f"playlist {name}"
                return await send(
                    b"HTTP/1.1 200 OK\r\nContent-Type: audio/x-mpegurl; charset=utf-8\r\n"
                    b"Content-Length: %d\r\nConnection: close\r\n\r\n"
                    % len(data)
                    + (b"" if method == "HEAD" else data)
                )
            if fixed:
                chan = fixed
            else:
                q = urllib.parse.parse_qs(url.query)
                given = (q.get("id") or q.get("content_id") or [None])[0] or next(
                    iter(re.findall(r"[0-9a-fA-F]{40}", url.path)), None
                )
                if not given:
                    outcome = "404, no content id in the URL"
                    return await send(
                        b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n"
                    )
                # only content ids: anything else would be fetched or opened as a
                # URL or a local file on behalf of whoever can reach this server
                cid = content_id(given)
                if not cid:
                    outcome = f"400, not a content id: {given[:60]!r}"
                    return await send(
                        b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n"
                    )
                old = channels.get(cid)
                if (
                    old is None
                    or (old.done() and old.exception())
                    or (old.done() and old.result().task.done())  # died: start over
                ):
                    channels[cid] = asyncio.create_task(
                        Channel.open(cid, cfg.server.require_listed)
                    )
                task = channels[cid]
                try:
                    chan = await asyncio.shield(task)
                except Exception as e:  # noqa: BLE001 - reported to the HTTP client
                    if channels.get(cid) is task:
                        del channels[cid]  # the next request tries again
                    log.warning("cannot open %s: %s", cid, e)
                    outcome = f"cannot open: {e}"
                    status = (
                        b"503 Service Unavailable"
                        if isinstance(e, ChannelDead)
                        else b"502 Bad Gateway"
                    )
                    return await send(
                        b"HTTP/1.1 " + status + b"\r\nContent-Length: 0\r\n\r\n"
                    )
            ok = b"HTTP/1.1 200 OK\r\nContent-Type: video/mp2t\r\nConnection: close\r\n\r\n"
            if method == "HEAD":
                outcome = "HEAD"
                return await send(ok)
            # the 200 goes out with the first video, so a channel that dies before
            # producing any gets a 503 and players/Dispatcharr can fail over at once
            answered = False

            async def send_video(data):
                nonlocal answered, sent
                if not answered:
                    answered = True
                    log.info("%s: 200 after %.1fs", client, time.monotonic() - t0)
                    await send(ok)
                await send(data)
                sent += len(data)

            # stop as soon as the client hangs up, even if no data is flowing
            # (a stalled channel never writes, so a dead socket would go unnoticed)
            async def hung_up():
                while await reader.read(1 << 16):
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
            outcome = "client hung up" if tasks[1] in done else "stream ended"
            if not answered:  # channel died before any video
                if tasks[1] not in done:
                    outcome = "503, no video"
                return await send(
                    b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\n\r\n"
                )
            for t in done:
                t.result()
        except (
            ConnectionError,
            OSError,
            ValueError,
            asyncio.IncompleteReadError,
            asyncio.LimitOverrunError,
        ) as e:
            outcome = f"{outcome} ({e!r})"
        finally:
            writer.close()
            log.info(
                "%s: done after %.1fs, %d bytes sent: %s",
                client,
                time.monotonic() - t0,
                sent,
                outcome,
            )
            if cid:
                task = asyncio.create_task(close_if_idle(cid))
                reapers.add(task)
                task.add_done_callback(reapers.discard)

    host, port = cfg.server.bind, cfg.server.port
    server = await asyncio.start_server(handle, host, port)
    log.warning(
        "serving on http://%s:%d/%s",
        host,
        port,
        "" if fixed else "ace/getstream?id=<content_id>",
    )
    await server.serve_forever()
