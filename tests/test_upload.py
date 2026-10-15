import struct
from types import SimpleNamespace

from aceclient.config import cfg
from aceclient.peer import HAVE, LOST
from aceclient.swarm import Swarm


def swarm():
    t = SimpleNamespace(
        infohash=bytes(20), content_len=60000, bitrate=60000, chunk_len=4, n_chunks=3
    )
    return Swarm(t, [], lambda data: None)


def peer(sent, got=0, wants=False):
    p = SimpleNamespace(
        since=1.0, writer=True, am_choking=True, wants=wants, got_bytes=got
    )
    p.send = lambda kind, payload=b"": sent.append((p, kind, payload))
    p.choke = lambda choking: setattr(p, "am_choking", choking)
    return p


def test_keep_announces_and_evicts(monkeypatch):
    monkeypatch.setattr(cfg.upload, "pieces", 2)
    s, sent = swarm(), []
    s.connected = {"a": peer(sent)}
    for i in (10, 11, 12):
        s.keep(i, b"x" * 12, 1.0 + i)
    assert sorted(s.store) == [11, 12]
    told = [(k, struct.unpack(">Q", m)[0]) for _, k, m in sent]
    assert told == [(HAVE, 10), (HAVE, 11), (HAVE, 12), (LOST, 10)]


def test_bitfield_and_chunks():
    s = swarm()
    s.store = {100: (5.0, b"abcdefghijkl"), 103: (6.0, b"mnopqrstuvwx")}
    first, count = struct.unpack(">QI", s.bitfield()[:12])
    assert (first, count) == (100, 4)
    assert s.bitfield()[12:] == bytes([0b10010000])
    assert s.chunk(103, 1) == (6.0, b"qrst")
    assert s.chunk(103, 3) is None and s.chunk(101, 0) is None


def test_rechoke_fills_slots_with_those_that_feed_us(monkeypatch):
    monkeypatch.setattr(cfg.upload, "slots", 2)
    s, sent = swarm(), []
    a, b, c = peer(sent, 10, True), peer(sent, 30, True), peer(sent, 20, True)
    idle = peer(sent, 99, False)
    s.connected = {1: a, 2: b, 3: c, 4: idle}
    s.rechoke()
    assert [p.am_choking for p in (a, b, c, idle)] == [True, False, False, True]
    b.wants = False  # b stops asking: its slot goes to a
    s.rechoke()
    assert [p.am_choking for p in (a, b, c)] == [False, True, False]
