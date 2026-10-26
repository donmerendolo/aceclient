import math
import struct
from types import SimpleNamespace

from aceclient.config import cfg
from aceclient.peer import HAVE, LOST
from aceclient.swarm import Swarm
from aceclient.upload import Uploads

T = SimpleNamespace(
    infohash=bytes(20), content_len=60000, bitrate=60000, chunk_len=4, n_chunks=3
)


def swarm():
    return Swarm(T, [], lambda data: None)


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


def test_good_peers_remembered_and_tried_first(monkeypatch, tmp_path):
    from aceclient import connections as sw

    monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
    monkeypatch.setattr(sw, "_good_peers", None)
    s = swarm().peers
    good = SimpleNamespace(incoming=False, got_bytes=500, addr=("192.0.2.7", 8621))
    poor = SimpleNamespace(incoming=False, got_bytes=0, addr=("192.0.2.8", 8621))
    them = SimpleNamespace(incoming=True, got_bytes=900, addr=("192.0.2.9", 40000))
    s.connected.update({1: good, 2: poor, 3: them})
    s.remember()
    monkeypatch.setattr(sw, "_good_peers", None)  # as after a restart
    assert ("192.0.2.7", 8621) in swarm().peers.known
    assert ("192.0.2.9", 40000) not in swarm().peers.known  # incoming: ephemeral port


def test_pieces_kept_to_serve_follow_the_pace():
    s = uploads()
    s.secs = lambda: 0.5
    assert s.room() == math.ceil(cfg.upload.keep / 0.5)
    s.secs = lambda: 2.0
    assert s.room() == math.ceil(cfg.upload.keep / 2.0)


def test_numberings_are_told_apart_in_seconds(monkeypatch):
    monkeypatch.setattr(cfg.peers, "numbering_span", 600.0)
    s = swarm()
    a, b = SimpleNamespace(have={1000}), SimpleNamespace(have={2400})  # 1400 apart
    s.pace.piece_secs = 0.4  # 560 s apart: the same source
    assert len(s.numberings([a, b])) == 1
    s.pace.piece_secs = 2.0  # 2800 s apart: another one
    assert len(s.numberings([a, b])) == 2
