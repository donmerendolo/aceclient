import asyncio
import struct

import pytest

from aceclient import listen
from aceclient.config import cfg


def test_forward_says_the_lifetime_the_gateway_granted(monkeypatch):
    def natpmp(gateway, source, request, reply_len, what):
        if request[1] == 0:  # public address
            return struct.pack(">BBHI", 0, 128, 0, 0) + bytes([198, 51, 100, 7])
        # the gateway grants 30 s, less than asked for
        return struct.pack(">BBHIHHI", 0, 130, 0, 0, 8621, 40000, 30)

    monkeypatch.setattr(listen, "natpmp", natpmp)
    assert listen.forward("10.2.0.1", "10.2.0.2", 8621) == (
        "198.51.100.7",
        40000,
        8621,
        30,
    )


def test_the_mapping_is_renewed_at_half_the_lifetime_granted(monkeypatch):
    clock, asked = [0.0], []
    monkeypatch.setattr(cfg.vpn, "port_forwarding", True)
    monkeypatch.setattr(cfg.vpn, "source", "10.2.0.2")
    monkeypatch.setattr(listen.time, "monotonic", lambda: clock[0])

    def forward(gateway, source, internal, public=0):
        asked.append(clock[0])
        return "198.51.100.7", 40000, internal, 30  # 30 s granted

    async def start(self, address):
        self.server, self.address, self.local_port = True, address, 8621

    real_sleep = asyncio.sleep

    async def sleep(secs):  # a second of the loop: on the fake clock
        clock[0] += secs
        if clock[0] >= 50:
            raise asyncio.CancelledError
        await real_sleep(0)

    monkeypatch.setattr(listen, "forward", forward)
    monkeypatch.setattr(listen.Listener, "start", start)
    monkeypatch.setattr(listen.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(listen.Listener().run())
    assert asked == [0.0, 15.0, 30.0, 45.0]


def test_incoming_without_peername_closes_cleanly():
    from types import SimpleNamespace

    closed = []
    writer = SimpleNamespace(
        get_extra_info=lambda k: None, close=lambda: closed.append(1)
    )
    asyncio.run(listen.Listener().handle(None, writer))
    assert closed == [1]
