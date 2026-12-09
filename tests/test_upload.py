import math
import struct
from types import SimpleNamespace

from aceclient.config import cfg
from aceclient.peer import HAVE, LOST
from aceclient.upload import Uploads

T = SimpleNamespace(
    infohash=bytes(20), content_len=60000, bitrate=60000, chunk_len=4, n_chunks=3
)


def uploads(*peers):
    return Uploads(T, {p.addr: p for p in peers}, lambda: 1.0)  # 1 s per piece


def peer(sent, got=0, wants=False, rate=None, name=None):
    p = SimpleNamespace(
        since=1.0, writer=True, am_choking=True, wants=wants, got_bytes=got
    )
    p.addr = (name or f"p{id(p)}", 1)
    p.rate = lambda now: rate
    p.send = lambda kind, payload=b"": sent.append((p, kind, payload))
    p.choke = lambda choking: setattr(p, "am_choking", choking)
    return p


def test_keep_announces_and_evicts(monkeypatch):
    monkeypatch.setattr(cfg.upload, "keep", 2.0)  # 2 s: two pieces
    sent = []
    s = uploads(peer(sent))
    for i in (10, 11, 12):
        s.keep(i, b"x" * 12, 1.0 + i)
    assert sorted(s.store) == [11, 12]
    told = [(k, struct.unpack(">Q", m)[0]) for _, k, m in sent]
    assert told == [(HAVE, 10), (HAVE, 11), (HAVE, 12), (LOST, 10)]


def test_bitfield_and_chunks():
    s = uploads()
    s.store = {100: (5.0, b"abcdefghijkl"), 103: (6.0, b"mnopqrstuvwx")}
    first, count = struct.unpack(">QI", s.bitfield()[:12])
    assert (first, count) == (100, 4)
    assert s.bitfield()[12:] == bytes([0b10010000])
    assert s.chunk(103, 1) == (6.0, b"qrst")
    assert s.chunk(103, 3) is None and s.chunk(101, 0) is None


def test_slots_go_to_those_feeding_us_now_plus_one_in_turn(monkeypatch):
    from aceclient import upload as up

    clock = [100.0]
    monkeypatch.setattr(up.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(up.random, "randint", lambda a, b: b)  # newcomers last
    monkeypatch.setattr(cfg.upload, "slots", 2)
    sent = []
    # a sent us the most in total, long ago; b and c are sending us now
    a = peer(sent, got=10**9, wants=True, rate=0.0, name="a")
    b = peer(sent, wants=True, rate=30_000.0, name="b")
    c = peer(sent, wants=True, rate=20_000.0, name="c")
    idle = peer(sent, wants=False, rate=99_000.0, name="idle")
    s = uploads(a, b, c, idle)
    s.rechoke()
    # b: the best feeder now; a: the turn (optimistic) slot; idle doesn't ask
    assert [p.am_choking for p in (a, b, c, idle)] == [False, False, True, True]
    b.wants = False  # b stops asking: its slot is filled at once, in turn order
    s.rechoke()
    assert [p.am_choking for p in (a, b, c)] == [False, True, False]
    b.wants = True  # wants back in, but slots aren't reconsidered every second
    clock[0] += 3
    s.rechoke()
    assert b.am_choking
    clock[0] += 10  # now they are: b feeds us best, a keeps the turn slot
    s.rechoke()
    assert [p.am_choking for p in (a, b, c)] == [False, False, True]
    clock[0] += 30  # the turn moves on: from a to c
    s.rechoke()
    assert [p.am_choking for p in (a, b, c)] == [True, False, False]


def test_pieces_kept_to_serve_follow_the_pace():
    s = uploads()
    s.secs = lambda: 0.5
    assert s.room() == math.ceil(cfg.upload.keep / 0.5)
    s.secs = lambda: 2.0
    assert s.room() == math.ceil(cfg.upload.keep / 2.0)


def test_each_peers_upload_rate_is_sampled():
    import collections

    from aceclient.upload import rate

    a, b = peer([]), peer([])
    for p in (a, b):
        p.uploaded, p.up_samples = 0, collections.deque(maxlen=6)
    s = uploads(a, b)
    for t in range(4):
        a.uploaded = 1000 * t  # 1000 B/s; b sends nothing
        s.sample(100.0 + t)
    assert rate(a.up_samples) == 1000 and rate(b.up_samples) == 0
