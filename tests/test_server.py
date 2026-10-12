import asyncio
import socket

import pytest

from aceclient import server
from aceclient.config import cfg


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def get(port, target):
    for _ in range(50):
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            break
        except OSError:
            await asyncio.sleep(0.02)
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
