import asyncio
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
    monkeypatch.setattr(cfg.stream, "start_behind", 1.0)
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


def test_what_viewers_have_in_memory_is_served_too(monkeypatch):
    s = uploads()
    s.secs = lambda: 1.0
    monkeypatch.setattr(cfg.stream, "start_behind", 20.0)
    for keep, room in ((5.0, 20), (60.0, 60), (0.0, 0)):
        monkeypatch.setattr(cfg.upload, "keep", keep)
        assert s.room() == room


def test_what_a_viewer_behind_waits_for_is_served_until_it_has_it(monkeypatch):
    from aceclient.channel import Output

    monkeypatch.setattr(cfg.upload, "keep", 2.0)
    monkeypatch.setattr(cfg.stream, "start_behind", 2.0)
    out, sent, q = Output(), [], asyncio.Queue()
    s = uploads(peer(sent))
    s.secs, s.waiting = lambda: 1.0, out.waiting
    out.join(q)  # paused: it reads nothing
    for i in range(10):
        s.keep(i, b"x" * 12, 1.0)
        q.put_nowait((b"x",))
    assert len(s.store) == 9 and s.chunk(1, 0)  # not yet told of the last one
    while not q.empty():  # it caught up
        q.get_nowait()
    s.keep(10, b"x" * 12, 1.0)
    assert sorted(s.store) == [9, 10]
    lost = [struct.unpack(">Q", m)[0] for _, k, m in sent if k == LOST]
    assert lost == list(range(9))


def test_each_peers_upload_rate_is_sampled():
    import collections

    from aceclient.pace import Smooth
    from aceclient.upload import rate

    a, b, connecting = peer([]), peer([]), peer([])
    connecting.since = None
    for p in (a, b, connecting):
        p.uploaded, p.up_samples = 0, collections.deque(maxlen=6)
        p.up_smooth = Smooth()
    s = uploads(a, b, connecting)
    for t in range(4):
        a.uploaded = 1000 * t  # 1000 B/s; b sends nothing
        connecting.uploaded = 5000 * t
        s.sample(100.0 + t)
    assert rate(a.up_samples) == 1000 and rate(b.up_samples) == 0
    assert a.up_smooth.get() == 1000 and b.up_smooth.get() == 0
    # connecting peers (since is None) are not sampled
    assert len(connecting.up_samples) == 0 and connecting.up_smooth.value is None
    # channel smooth rate tracks upload samples too
    s.uploaded = 4000
    s.sample(104.0)
    assert s.smooth.get() > 0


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


def test_changing_keep_to_zero_withdraws_stored_pieces_even_when_stalled(monkeypatch):
    sent = []
    p = peer(sent)
    p.up_samples, p.uploaded = [], 0
    s = uploads(p)
    s.keep(10, b"x" * 12, 1.0)
    monkeypatch.setattr(cfg.upload, "keep", 0.0)
    assert s.bitfield() is None and s.chunk(10, 0) is None
    s.sample(2.0)
    s.sample(3.0)
    assert not s.store
    assert [kind for _, kind, _ in sent] == [HAVE, LOST]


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


def _auto_peer(name, wants=True, up_rate=0, lat=0.05, qlen=0, req_at=100.0):
    import collections

    p = peer([], wants=wants, rate=0.0, name=name)
    p.uploads = collections.deque((1, i) for i in range(qlen))
    p.upload_at = {(1, i): req_at for i in range(qlen)}
    p.up_latencies = collections.deque([(req_at, lat)] if lat is not None else [])
    p.up_cancels = collections.deque()
    p.last_upload_req = req_at
    p.up_samples = collections.deque([(req_at - 5.0, 0), (req_at, int(up_rate * 5))])
    return p


def test_auto_slots_grow_shrink_multiplicatively_and_ignore_stale_samples(monkeypatch):
    from aceclient import upload as up

    clock = [100.0]
    monkeypatch.setattr(up.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(up.random, "randint", lambda a, b: b)
    monkeypatch.setattr(cfg.upload, "slots", 0)
    monkeypatch.setattr(cfg.peers, "max_peers", 12)

    # T has content_len=60000, secs=1.0 -> stream bitrate B = 60_000 B/s
    peers = [
        _auto_peer(f"p{i}", up_rate=60_000, lat=0.05, req_at=100.0) for i in range(10)
    ]
    s = uploads(*peers)
    s.auto_slots = 6
    # 6 unchoked, 4 choked, all clear -> grows +1 to 7
    for p in peers[:6]:
        p.am_choking = False
    s.rechoke()
    assert s.auto_slots == 7

    # Single slow receiver (1 of 7) must NOT trigger shrink
    clock[0] = 115.0
    for p in peers[:7]:
        p.up_latencies.append((114.0, 0.05))
        p.up_samples.append((114.0, p.up_samples[-1][1] + 60_000 * 14))
        p.last_upload_req = 114.0
    peers[0].uploads.extend((2, i) for i in range(8))
    peers[0].upload_at = {(2, i): 112.0 for i in range(8)}
    peers[0].up_latencies.append((114.0, 2.5))
    peers[0].up_samples.clear()
    peers[0].up_samples.extend([(109.0, 0), (114.0, 50_000)])  # 10 KB/s < B
    s.rechoke()
    assert s.auto_slots == 7  # immune to 1 slow peer

    # True uplink overload: 5 of 7 queued and receiving 62 KB/s (< 1.10 * 60 KB/s margin)
    clock[0] = 130.0
    for p in peers[:5]:
        p.uploads.clear()
        p.uploads.extend((3, i) for i in range(6))
        p.upload_at = {(3, i): 129.0 for i in range(6)}
        p.up_latencies.append((129.0, 0.5))
        p.up_samples.clear()
        p.up_samples.extend([(124.0, 0), (129.0, 62_000 * 5)])  # 1.03x B < 1.10x B
        p.last_upload_req = 129.0
    s.auto_slots = 10
    s.rechoke()
    assert s.auto_slots == 8  # multiplicative decrease: floor(10 * 0.8) = 8

    # Next tick 10 s later: stale pre-shrink samples (<= 130.0) must NOT cause double-shrink
    clock[0] = 140.0
    s.rechoke()
    assert s.auto_slots == 8


def test_auto_slots_demotes_idle_unchoked_and_scales_optimistic_slots(monkeypatch):
    from aceclient import upload as up

    clock = [200.0]
    monkeypatch.setattr(up.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(up.random, "randint", lambda a, b: b)
    monkeypatch.setattr(cfg.upload, "slots", 0)
    monkeypatch.setattr(cfg.peers, "max_peers", 12)

    # 8 unchoked (6 active downloaders + 2 idle for >15s) and 4 choked waiting
    active = [
        _auto_peer(f"act{i}", up_rate=60_000, lat=0.05, req_at=198.0) for i in range(6)
    ]
    idle = [_auto_peer(f"idle{i}", up_rate=0, lat=None, req_at=150.0) for i in range(2)]
    waiting = [
        _auto_peer(f"wait{i}", up_rate=0, lat=None, req_at=0.0) for i in range(4)
    ]
    for p in active + idle:
        p.am_choking = False
    s = uploads(*(active + idle + waiting))
    s.auto_slots = 8
    s.shrunk_at = 190.0  # in cooldown so slots stay 8
    s.turns = [p.addr for p in active + idle + waiting]
    s.rechoke()
    # With 8 slots and choked peers waiting: opt = max(1, 8 // 4) = 2 -> 6 keep + 2 optimistic
    # All 6 active peers keep their slots; the 2 idle peers yield to 2 waiting peers!
    assert all(not p.am_choking for p in active)
    assert all(p.am_choking for p in idle)
    assert sum(not p.am_choking for p in waiting) == 2


def test_auto_slots_backs_off_when_throttled_by_max_rate(monkeypatch):
    from aceclient import upload as up

    clock = [100.0]
    monkeypatch.setattr(up.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(cfg.upload, "slots", 0)
    p1 = _auto_peer("p1", up_rate=30_000, lat=0.5, qlen=5, req_at=99.0)
    p2 = _auto_peer("p2", up_rate=60_000, lat=0.05, qlen=0, req_at=99.0)
    p1.am_choking = p2.am_choking = False
    s = uploads(p1, p2)
    s.auto_slots = 2
    s.throttled_at = 98.0  # upload.max_rate actively delayed a chunk
    s.rechoke()
    assert s.auto_slots == 1  # backs off down to floor of 1
