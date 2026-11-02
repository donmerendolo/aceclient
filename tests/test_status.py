import asyncio
import contextvars
import json
import logging
from types import SimpleNamespace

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
        logging.getLogger().setLevel(old)
    finally:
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


def test_the_page_and_its_data_are_served(monkeypatch):
    from aceclient import server

    monkeypatch.setattr(status, "records", {})
    status.opened(transport("e" * 40))
    monkeypatch.setattr(cfg.server, "port", 18998)

    async def get(target):
        r, w = await asyncio.open_connection("127.0.0.1", 18998)
        w.write(f"GET {target} HTTP/1.1\r\n\r\n".encode())
        await w.drain()
        data = await r.read()
        w.close()
        return data

    async def main():
        task = asyncio.create_task(server.serve_http())
        await asyncio.sleep(0.1)
        try:
            return await get("/status"), await get("/status.json")
        finally:
            task.cancel()

    page, data = asyncio.run(main())
    assert page.startswith(b"HTTP/1.1 200 OK") and b"<title>aceclient</title>" in page
    body = json.loads(data.split(b"\r\n\r\n", 1)[1])
    assert body["channels"][0]["name"] == "Channel e"


def test_a_card_folds_only_after_a_while_without_viewers(monkeypatch):
    from aceclient import channel

    clock = [100.0]
    monkeypatch.setattr(channel.time, "monotonic", lambda: clock[0])
    out = channel.Output()
    assert out.alone_for(100.0) == 0.0  # just opened: not idle yet for long
    clock[0] = 103.0
    q = object()
    out.queues[q] = 103.0  # a viewer
    out.alone_since = None
    assert out.alone_for(150.0) == 0.0
    clock[0] = 160.0
    out.leave(q)  # it goes
    assert out.alone_for(190.0) == 30.0
