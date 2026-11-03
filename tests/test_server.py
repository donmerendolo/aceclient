import asyncio
from types import SimpleNamespace

import pytest
from netutil import connect, free_port

from aceclient import server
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
        await s.close_if_idle("a")
        await s.close_if_idle("b")
        await asyncio.sleep(0)
        closed = {c for c, ch in chans.items() if ch.task.cancelled()}
        for ch in chans.values():
            ch.task.cancel()
        return closed, set(s.channels)

    assert asyncio.run(run()) == ({"a"}, {"b"})
