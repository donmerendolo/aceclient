import asyncio
import contextlib
import gc
import json
import logging
from types import SimpleNamespace

import pytest
from hypothesis import given
from hypothesis import strategies as st
from netutil import connect, free_port

from aceclient import server, stats, web
from aceclient.channel import Output
from aceclient.config import cfg


async def get(port, target):
    reader, writer = await connect(port)
    writer.write(f"GET {target} HTTP/1.1\r\n\r\n".encode())
    status = (await reader.readline()).decode()
    writer.close()
    return status


@pytest.mark.parametrize(
    "target",
    [
        "/ace/getstream?id=/dev/zero",
        "/ace/getstream?id=http://192.168.1.1/reboot",
        "/ace/getstream?content_id=file.acelive",
    ],
)
def test_only_content_ids_are_opened(monkeypatch, target):
    opened = []

    async def never(src, *a):
        opened.append(src)
        raise AssertionError("must not open")

    monkeypatch.setattr(server.Channel, "open", never)
    monkeypatch.setattr(cfg.server, "port", free_port())
    monkeypatch.setattr(cfg.server, "bind", "127.0.0.1")

    async def run():
        task = asyncio.create_task(server.serve_http())
        try:
            return await get(cfg.server.port, target)
        finally:
            task.cancel()

    assert asyncio.run(run()).startswith("HTTP/1.1 400")
    assert opened == []


def test_a_channel_that_ended_answers_503_at_once(monkeypatch):
    monkeypatch.setattr(cfg.server, "port", free_port())
    monkeypatch.setattr(cfg.server, "bind", "127.0.0.1")
    out = Output()
    out(b"\x47" + bytes(187))  # it played a while
    out.close()  # and died
    chan = SimpleNamespace(out=out)

    async def run():
        task = asyncio.create_task(server.serve_http(chan))  # a fixed channel
        try:
            return await asyncio.wait_for(get(cfg.server.port, "/"), 2)
        finally:
            task.cancel()

    assert asyncio.run(run()).startswith("HTTP/1.1 503")


def test_only_a_channel_nobody_watches_is_closed(monkeypatch):
    monkeypatch.setattr(cfg.server, "idle_close", 0)

    async def run():
        s = server.Server()
        chans = {}
        for cid, viewers in (("a", {}), ("b", {"q": 0})):
            swarm = asyncio.create_task(asyncio.sleep(60))
            chans[cid] = SimpleNamespace(
                task=swarm, out=SimpleNamespace(queues=viewers)
            )
            s.channels[cid] = asyncio.create_task(asyncio.sleep(0, chans[cid]))
        await asyncio.sleep(0)
        await s.close_if_idle(chans["a"])
        await s.close_if_idle(chans["b"])
        await asyncio.sleep(0)
        closed = {c for c, ch in chans.items() if ch.task.cancelled()}
        for ch in chans.values():
            ch.task.cancel()
        return closed, set(s.channels)

    assert asyncio.run(run()) == ({"a"}, {"b"})


def test_content_ids_of_one_stream_share_a_channel_and_close_with_it(monkeypatch):
    monkeypatch.setattr(cfg.server, "idle_close", 0)
    made = []

    async def fake_open(cid, listed, open_one):  # every id: the same infohash
        if chan := open_one(IH):
            return chan
        made.append(cid)
        return SimpleNamespace(
            t=SimpleNamespace(infohash=IH),
            task=asyncio.create_task(asyncio.sleep(60)),
            out=SimpleNamespace(queues={}),
        )

    monkeypatch.setattr(server.Channel, "open", fake_open)

    async def run():
        s = server.Server()
        a = await s.channel("a")
        s.schedule_reap(a)
        first = s.reapers[a.task]
        b = await s.channel("b")
        assert not s.reapers
        await asyncio.sleep(0)
        assert first.cancelled() and not a.task.done()
        await s.close_if_idle(b)
        await asyncio.sleep(0)
        return a is b, made, set(s.channels), a.task.cancelled()

    assert asyncio.run(run()) == (True, ["a"], set(), True)


# The engine's playback sessions (docs/protocolo.md, "La API HTTP del engine")

CID = "c" * 40
IH = bytes.fromhex("ab" * 20)


async def ask(port, target):
    """(status line, headers, body) of a GET."""
    reader, writer = await connect(port)
    writer.write(f"GET {target} HTTP/1.1\r\nHost: box:{port}\r\n\r\n".encode())
    head = (await reader.readuntil(b"\r\n\r\n")).decode()
    body = await reader.read()
    writer.close()
    first, *rest = head.split("\r\n")
    headers = dict(h.split(": ", 1) for h in rest if h)
    return first, headers, body


@pytest.fixture
def api(monkeypatch):
    """A server whose channels are fakes: run(test) gives test the port."""
    monkeypatch.setattr(cfg.server, "port", free_port())
    monkeypatch.setattr(cfg.server, "bind", "127.0.0.1")
    outs = []

    async def fake_open(cid, *a):
        out = Output()
        outs.append(out)
        task = asyncio.create_task(asyncio.sleep(60))
        task.add_done_callback(lambda _: out.close())
        return SimpleNamespace(
            t=SimpleNamespace(infohash=IH),
            out=out,
            task=task,
            record=SimpleNamespace(swarm=None),
        )

    monkeypatch.setattr(server.Channel, "open", fake_open)

    def run(test):
        async def main():
            task = asyncio.create_task(server.serve_http())
            try:
                return await asyncio.wait_for(test(cfg.server.port, outs), 5)
            finally:
                task.cancel()

        return asyncio.run(main())

    return run


def test_zero_idle_close_allows_redirect_then_closes_after_last_viewer(
    api, monkeypatch
):
    from tsdata import IDR, PAT, PMT

    monkeypatch.setattr(cfg.server, "idle_close", 0.0)

    async def test(port, outs):
        _, headers, _ = await ask(port, f"/ace/getstream?id={CID}")
        await asyncio.sleep(0.01)  # let an immediate idle timer run
        outs[0](PAT + PMT + IDR)
        reader, writer = await connect(port)
        path = headers["Location"]
        writer.write(f"GET {path} HTTP/1.1\r\n\r\n".encode())
        try:
            assert (await reader.readline()).startswith(b"HTTP/1.1 200")
        finally:
            writer.close()
            await writer.wait_closed()
        while not outs[0].closed:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
        assert (await ask(port, path))[0].startswith("HTTP/1.1 404")

    api(test)


def test_unused_json_url_expires_with_no_viewers(api, monkeypatch):
    monkeypatch.setattr(cfg.server, "idle_close", 0.0)
    monkeypatch.setattr(server, "PLAYBACK_WAIT", 0.05)

    async def test(port, outs):
        _, _, body = await ask(port, f"/ace/getstream?id={CID}&format=json")
        path = json.loads(body)["response"]["playback_url"].split(str(port), 1)[1]
        while not outs[0].closed:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
        assert (await ask(port, path))[0].startswith("HTTP/1.1 404")

    api(test)


def test_head_keeps_the_video_url_pending_until_play_or_stop(api, monkeypatch):
    monkeypatch.setattr(cfg.server, "idle_close", 0.0)

    async def test(port, outs):
        _, _, body = await ask(port, f"/ace/getstream?id={CID}&format=json")
        urls = json.loads(body)["response"]
        path = urls["playback_url"].split(str(port), 1)[1]
        reader, writer = await connect(port)
        writer.write(f"HEAD {path} HTTP/1.1\r\n\r\n".encode())
        assert (await reader.read()).startswith(b"HTTP/1.1 200")
        writer.close()
        cmd = urls["command_url"].split(str(port), 1)[1]
        _, _, stopped = await ask(port, cmd + "?method=stop")
        assert json.loads(stopped)["response"] == "ok"
        while not outs[0].closed:  # noqa: ASYNC110
            await asyncio.sleep(0.01)

    api(test)


def test_getstream_redirects_to_a_session_kept_per_pid(api):
    async def test(port, outs):
        a1 = await ask(port, f"/ace/getstream?id={CID}&pid=a")
        a2 = await ask(port, f"/ace/getstream?id={CID}&pid=a")
        b = await ask(port, f"/ace/getstream?id={CID}&pid=b")
        return a1, a2, b

    a1, a2, b = api(test)
    assert a1[0].startswith("HTTP/1.1 302")
    assert a1[1]["Location"].startswith(f"/ace/r/{IH.hex()}/")
    assert a1[1]["Location"] == a2[1]["Location"]  # the same player, again
    assert b[1]["Location"] != a1[1]["Location"]  # another one: its own session


def test_getstream_as_json_gives_the_engines_urls(api):
    async def test(port, outs):
        return await ask(port, f"/ace/getstream?content_id={CID}&format=json")

    first, _, body = api(test)
    d = json.loads(body)
    assert first.startswith("HTTP/1.1 200") and d["error"] is None
    r = d["response"]
    sid = r["playback_session_id"]
    assert len(sid) == 32 and r["infohash"] == IH.hex() and r["is_live"] == 1
    for key, what in (
        ("playback_url", "r"),
        ("stat_url", "stat"),
        ("command_url", "cmd"),
    ):
        assert r[key] == f"http://box:{cfg.server.port}/ace/{what}/{IH.hex()}/{sid}"


@pytest.mark.parametrize(
    "query, error",
    [
        ("format=json", "missing content descriptor"),
        ("format=json&url=http://192.168.1.1/x.acelive", "missing content descriptor"),
        ("format=json&id=/etc/passwd", "failed to load content"),
        (f"format=json&id={CID}&pid=" + "x" * 65, "failed to load content"),
    ],
)
def test_getstream_errors_as_json(api, query, error):
    async def test(port, outs):
        return await ask(port, f"/ace/getstream?{query}")

    first, _, body = api(test)
    assert first.startswith("HTTP/1.1 200")  # as the engine: the error is in the body
    assert json.loads(body) == {"response": None, "error": error}


def test_unknown_sessions_get_nothing(api):
    async def test(port, outs):
        made = json.loads((await ask(port, f"/ace/getstream?id={CID}&format=json"))[2])[
            "response"
        ]
        other = "0" * 32
        return [
            await ask(port, f"/ace/stat/{IH.hex()}/{other}"),
            await ask(port, f"/ace/cmd/{IH.hex()}/{other}?method=stop"),
            # a real session under another infohash: not that session either
            await ask(port, f"/ace/stat/{'0' * 40}/{made['playback_session_id']}"),
            await ask(port, f"/ace/r/{IH.hex()}/{other}"),
        ]

    *api_answers, play = api(test)
    for _, _, body in api_answers:
        assert json.loads(body) == {
            "response": None,
            "error": "unknown playback session id",
        }
    assert play[0].startswith("HTTP/1.1 404")


def test_stop_ends_the_sessions_readers_and_only_them(api):
    async def test(port, outs):
        urls = {}
        for pid in ("a", "b"):
            r = json.loads(
                (await ask(port, f"/ace/getstream?id={CID}&pid={pid}&format=json"))[2]
            )["response"]
            urls[pid] = r
        readers = {}
        for pid, r in urls.items():
            reader, writer = await connect(port)
            path = r["playback_url"].split(str(port), 1)[1]
            writer.write(f"GET {path} HTTP/1.1\r\n\r\n".encode())
            readers[pid] = reader, writer  # the writer kept: its socket stays open
        while len(outs[0].queues) < 2:  # noqa: ASYNC110 - both are watching
            await asyncio.sleep(0.01)
        stopped = await ask(
            port, urls["a"]["command_url"].split(str(port), 1)[1] + "?method=stop"
        )
        a = await readers["a"][0].read()  # ends: its session was stopped
        again = await ask(port, urls["a"]["stat_url"].split(str(port), 1)[1])
        b_alive = len(outs[0].queues)
        for _, w in readers.values():
            w.close()
        return stopped, a, again, b_alive

    stopped, a, again, b_alive = api(test)
    assert json.loads(stopped[2]) == {"response": "ok", "error": None}
    assert a.startswith(b"HTTP/1.1 503")  # hung up on (no video had come yet)
    assert json.loads(again[2])["error"] == "unknown playback session id"
    assert b_alive == 1  # b goes on watching


def test_stat_in_the_engines_names_and_types():
    swarm = SimpleNamespace(
        status=lambda now: {"peers": [{}, {}], "down": 690_500, "up": 1_999},
        phase=server.Phase.PLAYING,
        pace=SimpleNamespace(made={10: 1000.0, 11: 1001.0, 14: 1040.5}),
        newest=14,
        pieces=SimpleNamespace(next=12, received=5_000_000),
        upload=SimpleNamespace(uploaded=7),
        made_out=1001.2,
    )
    s = server.Session(CID, IH.hex(), "")
    d = server.stat(swarm, s)
    assert (d["status"], d["peers"], d["speed_down"], d["speed_up"]) == (
        "dl",
        2,
        690,
        1,
    )
    assert (d["downloaded"], d["uploaded"]) == (5_000_000, 7)
    assert d["playback_session_id"] == s.id and d["infohash"] == IH.hex()
    assert d["livepos"] == {
        "pos": "1001",
        "last": "1040",
        "live_first": "1000",
        "live_last": "1040",
        "first_ts": "1000",
        "last_ts": "1040",
        "is_live": "0",  # 39 s behind
        "buffer_pieces": "3",
    }
    swarm.phase, swarm.made_out = server.Phase.BUFFERING, None
    d = server.stat(swarm, s)
    assert d["status"] == "prebuf" and "livepos" not in d  # nothing out yet


def test_shutting_down_with_a_viewer_leaves_no_task_behind(api, caplog):
    async def test(port, outs):
        r = json.loads((await ask(port, f"/ace/getstream?id={CID}&format=json"))[2])
        _, writer = await connect(port)
        path = r["response"]["playback_url"].split(str(port), 1)[1]
        writer.write(f"GET {path} HTTP/1.1\r\n\r\n".encode())
        while not outs[0].queues:  # noqa: ASYNC110 - watching: then shut down
            await asyncio.sleep(0.01)

        async def until_shutdown():  # the viewer hangs up only then
            try:
                await asyncio.Future()
            finally:
                writer.close()

        test.viewer = asyncio.create_task(until_shutdown())

    api(test)
    gc.collect()  # a task left pending is reported when it is collected
    assert "Task was destroyed but it is pending" not in caplog.text


@given(st.binary(max_size=300))
def test_fuzz_request_head(raw):
    async def read():
        reader = asyncio.StreamReader()
        reader.feed_data(raw + b"\r\n\r\n")
        reader.feed_eof()
        writer = SimpleNamespace(get_extra_info=lambda key: ("127.0.0.1", 1))
        with contextlib.suppress(ValueError):  # answered 400 by the caller
            await server.Request(reader, writer).head()

    asyncio.run(read())


@pytest.mark.parametrize(
    "target, to", [("/", "live"), ("/status", "live"), ("/status/", "../live")]
)
def test_the_root_and_the_old_name_lead_to_the_live_page(api, caplog, target, to):
    with caplog.at_level(logging.DEBUG, logger="ace"):
        first, headers, _ = api(lambda port, outs: ask(port, target))
    assert first == "HTTP/1.1 302 Found" and headers["Location"] == to
    if target != "/":
        lines = [r for r in caplog.records if "/live" in r.getMessage()]
        lines += [r for r in caplog.records if "GET /status" in r.getMessage()]
        assert len(lines) == 2 and {r.levelno for r in lines} == {logging.DEBUG}


@pytest.mark.parametrize("target", ["/live", "/live/"])
def test_the_live_page_is_served(api, target):
    first, headers, body = api(lambda port, outs: ask(port, target))
    assert first == "HTTP/1.1 200 OK" and headers["Cache-Control"] == "no-store"
    assert headers["Content-Type"] == "text/html; charset=utf-8"
    assert body.decode() == web.render("live")


@pytest.mark.parametrize(
    "target",
    ["/live.json", "/live/live.json", "/status.json", "/status/status.json"],
)
def test_the_live_data_is_served_under_its_old_name_too(api, target, caplog):
    with caplog.at_level(logging.DEBUG, logger="ace"):
        first, headers, body = api(lambda port, outs: ask(port, target))
    assert first == "HTTP/1.1 200 OK" and headers["Cache-Control"] == "no-store"
    assert headers["Content-Type"] == "application/json"
    assert {"channels", "seq", "boot"} <= json.loads(body).keys()
    # asked every few seconds: only in the debug log
    lines = [r for r in caplog.records if r.getMessage().endswith((target, ": live"))]
    assert len(lines) == 2 and {r.levelno for r in lines} == {logging.DEBUG}


@pytest.mark.parametrize("target", ["/stats", "/stats/"])
def test_the_stats_page_is_served(api, target):
    first, headers, body = api(lambda port, outs: ask(port, target))
    assert first == "HTTP/1.1 200 OK" and headers["Cache-Control"] == "no-store"
    assert headers["Content-Type"] == "text/html; charset=utf-8"
    assert body.decode() == web.render("stats")


@pytest.mark.parametrize("target", ["/stats.json", "/stats/stats.json"])
def test_the_stats_are_served_as_data(api, target, caplog):
    stats.open_channel(IH.hex(), "Test channel")
    with caplog.at_level(logging.DEBUG, logger="ace"):
        first, headers, body = api(lambda port, outs: ask(port, target))
    assert first == "HTTP/1.1 200 OK" and headers["Cache-Control"] == "no-store"
    assert headers["Content-Type"] == "application/json"
    d = json.loads(body)
    (c,) = d["channels"]
    assert (c["infohash"], c["name"], c["open"]) == (IH.hex(), "Test channel", False)
    assert d["totals"]["opens"] == 1 and d["refresh"] == 10
    # asked every few seconds: only in the debug log
    lines = [r for r in caplog.records if "stats" in r.getMessage()]
    assert len(lines) == 2 and {r.levelno for r in lines} == {logging.DEBUG}


@pytest.mark.parametrize(
    "target", ["/stats", "/stats.json", "/live", "/live.json", "/status.json"]
)
def test_head_of_a_page_has_no_body(api, target):
    async def head(port, outs):
        reader, writer = await connect(port)
        writer.write(f"HEAD {target} HTTP/1.1\r\n\r\n".encode())
        answer = await reader.read()
        writer.close()
        return answer

    headers, body = api(head).split(b"\r\n\r\n")
    assert headers.startswith(b"HTTP/1.1 200 OK") and body == b""
    length = headers.partition(b"Content-Length: ")[2].partition(b"\r\n")[0]
    assert int(length) > 100


async def ask_with(port, target, extra):
    reader, writer = await connect(port)
    writer.write(f"GET {target} HTTP/1.1\r\nHost: box\r\n{extra}\r\n".encode())
    body = (await reader.read()).split(b"\r\n\r\n", 1)[1]
    writer.close()
    return json.loads(body)["response"]["playback_url"]


@pytest.mark.parametrize("trusted", [[], ["127.0.0.1"]])
def test_only_a_trusted_proxy_is_believed(api, monkeypatch, caplog, trusted):
    monkeypatch.setattr(cfg.server, "trusted_proxies", trusted)
    caplog.set_level("INFO", "ace")
    forwarded = "X-Forwarded-For: 6.6.6.6, 203.0.113.7\r\nX-Forwarded-Proto: https\r\n"
    url = api(
        lambda port, outs: ask_with(
            port, f"/ace/getstream?content_id={CID}&format=json", forwarded
        )
    )
    if trusted:  # the address the proxy added, not one the client made up
        assert (
            url.startswith("https://box/")
            and "203.0.113.7 (via 127.0.0.1)" in caplog.text
        )
        assert "6.6.6.6" not in caplog.text
    else:
        assert url.startswith("http://box/") and "203.0.113.7" not in caplog.text


def test_request_without_peername_and_early_hangup():
    writer = SimpleNamespace(get_extra_info=lambda k: None)
    r = server.Request(None, writer)
    assert r.client == "?:0"

    async def run():
        out = Output()
        chan = SimpleNamespace(out=out)
        sent = []
        req = SimpleNamespace(
            sent=0,
            outcome="error",
            stopped=asyncio.Event(),
            reader=SimpleNamespace(read=lambda n: asyncio.sleep(0, b"")),
            send=lambda data: asyncio.sleep(0, sent.append(data)),
        )
        await server.Server(chan).stream(req, "GET", chan)
        return req.outcome, sent

    outcome, sent = asyncio.run(run())
    assert outcome == "client hung up" and sent == []


def test_evicting_an_active_session_stops_its_readers(monkeypatch):
    monkeypatch.setattr(server, "MAX_SESSIONS", 1)
    srv = server.Server()
    first = srv.session_for(CID, IH.hex(), "a")
    reader = server.Request(None, SimpleNamespace(get_extra_info=lambda k: None))
    first.readers.add(reader)
    second = srv.session_for(CID, IH.hex(), "b")
    assert second.id in srv.sessions and first.id not in srv.sessions
    assert reader.stopped.is_set()


def test_empty_pid_requests_do_not_share_a_session():
    srv = server.Server()
    s1 = srv.session_for(CID, IH.hex(), "")
    s2 = srv.session_for(CID, IH.hex(), "")
    assert s1 is not s2 and s1.id != s2.id


def test_schedule_reap_resets_idle_timer_per_channel(monkeypatch):
    monkeypatch.setattr(cfg.server, "idle_close", 0.05)

    async def run():
        srv = server.Server()
        chan = SimpleNamespace(task=object(), out=Output())
        srv.schedule_reap(chan)
        first = srv.reapers[chan.task]
        srv.schedule_reap(chan)
        second = srv.reapers[chan.task]
        await asyncio.sleep(0)
        assert first.cancelled() and second is not first
        second.cancel()
        await asyncio.gather(first, second, return_exceptions=True)

    asyncio.run(run())


def test_invalid_host_header_and_ipv4_mapped_trusted_proxy(monkeypatch):
    monkeypatch.setattr(cfg.server, "trusted_proxies", ["127.0.0.1"])

    async def run():
        reader = asyncio.StreamReader()
        reader.feed_data(
            b"GET /ace/getstream?id="
            + CID.encode()
            + b" HTTP/1.1\r\n"
            + b"Host: evil.example@bad/path\r\n"
            + b"X-Forwarded-For: 203.0.113.9\r\n"
            + b"X-Forwarded-Proto: https\r\n\r\n"
        )
        reader.feed_eof()
        writer = SimpleNamespace(get_extra_info=lambda k: ("::ffff:127.0.0.1", 50000))
        req = server.Request(reader, writer)
        await req.head()
        return req

    req = asyncio.run(run())
    assert req.host is None
    assert req.scheme == "https" and req.client == "203.0.113.9 (via 127.0.0.1)"


def test_connection_limit_rejects_excess_clients(monkeypatch):
    monkeypatch.setattr(server, "MAX_CONNECTIONS", 1)

    async def run():
        srv = server.Server()
        srv.connections = 1
        closed = []
        writer = SimpleNamespace(close=lambda: closed.append(True))
        await srv.handle(None, writer)
        assert closed == [True] and srv.connections == 1

    asyncio.run(run())


def test_cancelling_serve_http_closes_active_streams_without_hanging(monkeypatch):
    # Regression: in Python 3.13, Server.serve_forever() waits in wait_closed()
    # for every connected client to hang up, so SIGTERM hung until systemd/Docker
    # sent SIGKILL whenever a viewer was reading a stream.
    from tsdata import IDR, PAT, PMT

    monkeypatch.setattr(cfg.server, "bind", "127.0.0.1")
    monkeypatch.setattr(cfg.server, "port", 0)

    async def run():
        cleaned = asyncio.Event()
        bound = asyncio.Event()
        joined = asyncio.Event()
        out = Output()
        orig_join = out.join

        def spy_join(*args):
            orig_join(*args)
            joined.set()

        out.join = spy_join
        real_start = asyncio.start_server
        bound_port = None

        async def spy_start(handler, host, port):
            nonlocal bound_port
            srv = await real_start(handler, host, port)
            bound_port = srv.sockets[0].getsockname()[1]
            bound.set()
            return srv

        monkeypatch.setattr(asyncio, "start_server", spy_start)

        async def swarm_loop():
            try:
                await asyncio.Future()
            finally:
                cleaned.set()

        chan_task = asyncio.create_task(swarm_loop())
        fixed = SimpleNamespace(out=out, task=chan_task)

        serve_task = asyncio.create_task(server.serve_http(fixed))
        await asyncio.wait_for(bound.wait(), 1.0)

        reader, writer = await asyncio.open_connection("127.0.0.1", bound_port)
        writer.write(b"GET / HTTP/1.1\r\nHost: localhost\r\n\r\n")
        await writer.drain()
        await asyncio.wait_for(joined.wait(), 1.0)
        # Deliver a keyframe so the client is actively streaming 200 OK video
        out(PAT + PMT + IDR)
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 1.0)
        assert head.startswith(b"HTTP/1.1 200 OK")

        # Simulate SIGTERM -> task cancellation while client is still connected
        serve_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(serve_task, 1.5)
        assert cleaned.is_set() and out.closed and chan_task.cancelled()
        # Client sees EOF promptly instead of hanging until SIGKILL
        rest = await asyncio.wait_for(reader.read(), 1.0)
        assert rest == PAT + PMT + IDR or rest == b""
        writer.close()
        await writer.wait_closed()

    asyncio.run(run())


def test_getstream_infohash_and_ace_index_playlist(monkeypatch):
    from aceclient import playlist as pl

    ih = "c" * 40
    opened = []

    async def fake_open(source, require_listed=False, open_one=None):
        opened.append(source)
        return SimpleNamespace(
            t=SimpleNamespace(infohash=bytes.fromhex(ih)),
            out=Output(),
            task=asyncio.create_task(asyncio.sleep(0)),
            record=SimpleNamespace(swarm=None),
        )

    monkeypatch.setattr(server.Channel, "open", staticmethod(fake_open))
    monkeypatch.setattr(
        pl,
        "live_index",
        lambda: {
            ih: {
                "infohash": ih,
                "name": "Index Channel",
                "availability": 1.0,
                "country": ["es"],
                "categories": ["sport"],
            }
        },
    )
    monkeypatch.setattr(cfg.server, "port", free_port())
    monkeypatch.setattr(cfg.server, "bind", "127.0.0.1")

    async def get(target, host="127.0.0.1:6878"):
        r, w = await connect(cfg.server.port)
        w.write(f"GET {target} HTTP/1.1\r\nHost: {host}\r\n\r\n".encode())
        await w.drain()
        data = await r.read()
        w.close()
        return data

    async def main():
        task = asyncio.create_task(server.serve_http())
        try:
            bad = await get("/ace/getstream?infohash=not-valid")
            ok = await get(f"/ace/getstream?infohash={ih}&format=json")
            m3u = await get("/ace/playlist/index.m3u?country=es", host="tv.lan:6878")
            bad_q = await get("/ace/playlist/index.m3u?min_bitrate=nope")
            return bad, ok, m3u, bad_q
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    import contextlib

    bad, ok, m3u, bad_q = asyncio.run(main())
    assert bad.startswith(b"HTTP/1.1 400 Bad Request")
    assert ok.startswith(b"HTTP/1.1 200 OK") and opened == [f"infohash:{ih}"]
    assert b"http://tv.lan:6878/ace/getstream?infohash=" + ih.encode() in m3u
    assert bad_q.startswith(b"HTTP/1.1 400 Bad Request")


def test_video_may_block_for_longer_than_other_writes(monkeypatch):
    """mpv reads nothing while it plays what it holds: how long a viewer may do
    that is Output's to say, not the limit of the server's other writes."""
    monkeypatch.setattr(server, "WRITE_TIMEOUT", 0.05)
    written = []

    async def drain():
        if written[-1] == b"video":
            await asyncio.sleep(0.2)

    async def consume(send):
        await send(b"video")
        await send(b"more")

    async def run():
        reader = asyncio.StreamReader()  # the player never hangs up
        writer = SimpleNamespace(
            get_extra_info=lambda _: None, write=written.append, drain=drain
        )
        r = server.Request(reader, writer)
        chan = SimpleNamespace(out=SimpleNamespace(consume=consume))
        await server.Server().stream(r, "GET", chan)

    asyncio.run(run())
    assert written[-1] == b"more"


def test_a_list_whose_name_has_spaces_and_accents_is_served(monkeypatch, tmp_path):
    (tmp_path / "l.m3u").write_text("#EXTM3U\n", encoding="utf-8")
    monkeypatch.setattr(
        cfg.playlists, "sources", {"mis fútbol": str(tmp_path / "l.m3u")}
    )
    monkeypatch.setattr(cfg.server, "port", free_port())

    async def run():
        task = asyncio.create_task(server.serve_http())
        try:
            r, w = await connect(cfg.server.port)
            w.write(b"GET /ace/playlist/mis%20f%C3%BAtbol.m3u HTTP/1.1\r\n\r\n")
            line = await r.readline()
            w.close()
            return line
        finally:
            task.cancel()

    assert asyncio.run(run()).startswith(b"HTTP/1.1 200")


@pytest.mark.parametrize("bind", ["127.0.0.1", "a..b"])
def test_an_address_it_cannot_serve_on_is_told_in_a_line(monkeypatch, bind):
    async def run():
        taken = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
        monkeypatch.setattr(cfg.server, "port", taken.sockets[0].getsockname()[1])
        monkeypatch.setattr(cfg.server, "bind", bind)
        try:
            await server.serve_http()
        finally:
            taken.close()

    with pytest.raises(SystemExit, match="cannot serve on"):
        asyncio.run(run())
