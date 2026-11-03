import asyncio
import contextvars
import json
import logging
from types import SimpleNamespace

from netutil import connect, free_port

from aceclient import status
from aceclient.config import cfg

log = logging.getLogger("ace")


def transport(cid):
    return SimpleNamespace(content_id=cid, name=f"  Channel {cid[0]} ")


def test_each_channel_keeps_its_own_log_lines(monkeypatch):
    monkeypatch.setattr(status, "records", {})
    logging.getLogger().addHandler(status.capture)
    try:

        async def channel(cid):
            _, context = status.opened(transport(cid))
            context.run(log.info, "%s: hello", cid[:8])
            await asyncio.create_task(peer(cid), context=context)
            log.info("the opener's, not the channel's")

        async def peer(cid):  # a task the channel starts: logs as the channel's
            log.warning("peer of %s", cid[:8])

        async def main():
            await asyncio.gather(channel("a" * 40), channel("b" * 40))
            log.info("not any channel's")

        old = logging.getLogger().level
        logging.getLogger().setLevel(logging.INFO)
        contextvars.copy_context().run(asyncio.run, main())
    finally:
        logging.getLogger().setLevel(old)
        logging.getLogger().removeHandler(status.capture)
    a = [text for _, _, text in status.records["a" * 40].events]
    assert a == ["aaaaaaaa: hello", "peer of aaaaaaaa"]
    assert status.records["b" * 40].name == "Channel b"


def test_only_the_last_closed_channels_are_kept(monkeypatch):
    monkeypatch.setattr(status, "records", {})
    monkeypatch.setattr(cfg.server, "status_closed", 2)
    for c in "abcd":
        r, _ = status.opened(transport(c * 40))
        r.close("closed: no viewers left")
    assert sorted(k[0] for k in status.records) == ["c", "d"]
    v = status.view()
    assert v["refresh"] == cfg.server.status_refresh
    assert [c["end"] for c in v["channels"]] == ["closed: no viewers left"] * 2


def test_the_page_and_its_data_are_served(monkeypatch, caplog):
    from aceclient import server

    monkeypatch.setattr(status, "records", {})
    status.opened(transport("e" * 40))
    monkeypatch.setattr(cfg.server, "port", free_port())
    monkeypatch.setattr(cfg.server, "bind", "127.0.0.1")

    async def get(target):
        r, w = await connect(cfg.server.port)
        w.write(f"GET {target} HTTP/1.1\r\n\r\n".encode())
        await w.drain()
        data = await r.read()
        w.close()
        return data

    async def main():
        task = asyncio.create_task(server.serve_http())
        try:
            return await get("/status"), await get("/status.json")
        finally:
            task.cancel()

    with caplog.at_level(logging.DEBUG, logger="ace"):
        page, data = asyncio.run(main())
    # asked every few seconds: only in the debug log
    assert all(
        r.levelno == logging.DEBUG for r in caplog.records if "status" in r.message
    )
    assert any("/status.json" in r.message for r in caplog.records)
    assert page.startswith(b"HTTP/1.1 200 OK") and b"<title>aceclient</title>" in page
    body = json.loads(data.split(b"\r\n\r\n", 1)[1])
    assert body["channels"][0]["name"] == "Channel e"


def test_a_card_says_how_long_it_has_been_idle(monkeypatch):
    monkeypatch.setattr(status, "records", {})
    r, _ = status.opened(transport("f" * 40))
    r.out = SimpleNamespace(queues={}, alone_for=lambda now: 42.0)
    r.out.repeating_for = lambda now: 0.0
    assert r.view(0.0)["idle_for"] == 42.0  # open, nobody watching for 42 s
    r.close("closed: no viewers left")
    r.closed -= 5
    assert 5 <= r.view(0.0)["idle_for"] < 6  # closed: since it closed


def test_the_newest_channels_go_first(monkeypatch):
    monkeypatch.setattr(status, "records", {})
    clock = [1000.0]
    monkeypatch.setattr(status.time, "time", lambda: clock[0])
    for c in "abcd":  # opened in this order, a second apart
        status.opened(transport(c * 40))
        clock[0] += 1
    status.records["a" * 40].close("closed: no viewers left")  # at 1004
    clock[0] += 1
    status.records["c" * 40].close("closed: no viewers left")  # at 1005
    v = status.view()
    # open: the newest first; then closed: the latest first
    assert [c["id"][0] for c in v["channels"]] == ["d", "b", "c", "a"]
    assert v["now"] == clock[0]
