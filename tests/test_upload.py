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


def test_bitfield_caps_huge_piece_gap():
    from aceclient.peer import MAX_BITFIELD

    s = uploads()
    s.store = {100: (1.0, b"a" * 12), 10**9: (2.0, b"b" * 12)}
    bf = s.bitfield()
    first, count = struct.unpack(">QI", bf[:12])
    assert count == MAX_BITFIELD and first == 10**9 - MAX_BITFIELD + 1


def test_keep_zero_sends_nothing(monkeypatch):
    monkeypatch.setattr(cfg.upload, "keep", 0.0)
    sent = []
    s = uploads(peer(sent))
    s.keep(10, b"x" * 12, 1.0)
    assert s.store == {} and sent == []


def test_cancelled_throttle_refunds_upload_clock(monkeypatch):
    import asyncio
    import contextlib

    from aceclient import upload as up

    monkeypatch.setattr(cfg.upload, "max_rate", 1.0)  # 1000 B/s
    monkeypatch.setattr(up, "UPLOAD_CLOCK", [0.0])
    s = uploads()

    async def run():
        await s.throttle(10_000)  # books 10 s ahead
        before = up.UPLOAD_CLOCK[0]
        task = asyncio.create_task(s.throttle(10_000))  # books another 10 s and sleeps
        await asyncio.sleep(0)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        assert up.UPLOAD_CLOCK[0] <= before + 0.1

    asyncio.run(run())


def test_room_is_capped_even_with_huge_keep(monkeypatch):
    from aceclient import upload as up

    monkeypatch.setattr(cfg.upload, "keep", 1e6)
    s = uploads()
    assert s.room() == up.MAX_UPLOAD_PIECES


def test_choked_peer_with_old_rate_does_not_keep_priority_upload_slot(monkeypatch):
    from aceclient import upload as up
    from aceclient.peer import CHOKE, Peer

    clock = [100.0]
    monkeypatch.setattr(up.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(up.random, "randint", lambda a, b: b)
    monkeypatch.setattr(cfg.upload, "slots", 1)

    def make_peer(ip):
        p = Peer(None, (ip, 8621))
        p.since, p.wants, p.writer = 1.0, True, True
        p.send = lambda *a: None
        return p

    # freeloader delivered fast once, then choked us; active feeds us now
    freeloader, active = make_peer("192.0.2.1"), make_peer("192.0.2.2")
    freeloader.delivered(100.0, 2_000_000)
    freeloader.on_message(bytes([CHOKE]))
    clock[0] = 115.0  # past RATE_WINDOW: freeloader's last_rate is stale
    active.delivered(114.0, 50_000)

    s = uploads(freeloader, active)
    # 2 slots: 1 priority (active) + 1 optimistic (freeloader)
    monkeypatch.setattr(cfg.upload, "slots", 2)
    other = make_peer("192.0.2.3")
    s.connected[other.addr] = other
    s.turns = [other.addr, freeloader.addr, active.addr]
    s.rechoke()
    # active wins the priority slot; other wins the turn slot; freeloader is choked
    assert not active.am_choking and not other.am_choking and freeloader.am_choking
