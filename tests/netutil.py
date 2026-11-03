"""Talking to a server a test starts on a free local port."""

import asyncio
import socket


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def connect(port):
    """Connect once the server listens (it starts in a task of its own)."""
    for _ in range(100):
        try:
            return await asyncio.open_connection("127.0.0.1", port)
        except OSError:
            await asyncio.sleep(0.01)
    return await asyncio.open_connection("127.0.0.1", port)
