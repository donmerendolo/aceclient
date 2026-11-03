import math
from types import SimpleNamespace

from aceclient.config import cfg
from aceclient.connections import Connections
from aceclient.pace import Pace
from aceclient.schedule import Pieces
from aceclient.stall import Stall, Stalls

PIECE = 1 << 19  # 512 KiB, 32 chunks


class FakePeer:
    def __init__(self, name, rate, have=range(100, 130), choked=False):
        self.addr, self._rate, self.choked = (name, 1), rate, choked
        self.have, self.pending, self.asked = set(have), {}, []
        self.slow, self.is_emitter, self.writer, self.closed = 0, False, self, False
        self.inflight_cap = None

    def pump(self):
        pass

    def rate(self, now):
        return self._rate

    def request(self, idx, chunks=None, first=False):
        self.pending[idx] = 0.0
        self.asked.append((idx, chunks))

    def forget(self, idx, cancel=False):
        self.pending.pop(idx, None)

    def close(self):
        self.closed = True


def pieces(peers, next_piece=100):
    t = SimpleNamespace(
        piece_len=PIECE, chunk_len=1 << 14, n_chunks=32, content_id="ab" * 20
    )
    s = Pieces(t, {p.addr: p for p in peers}, lambda: 1.0, lambda *a: None)
    s.next = next_piece
    return s


def test_fast_peers_get_more_pieces_and_the_next_one():
    fast, slow = FakePeer("fast", 1_000_000), FakePeer("slow", 50_000)
    s = pieces([fast, slow])
    s.request_missing([slow, fast], 129, now=10.0)
    assert fast.asked[0][0] == 100  # the piece due first goes to the fast one
    assert len(fast.pending) == 4  # 2 s of 1 MB/s in 512 KiB pieces
    assert len(slow.pending) == 1


def test_a_late_piece_is_asked_of_a_second_peer_for_what_is_missing():
    holder, other = FakePeer("holder", 20_000), FakePeer("other", 900_000)
    s = pieces([holder, other])
    holder.pending[100] = 0.0  # asked 5 s ago, still not in
    s.chunks[100] = {c: b"" for c in range(30)}  # 2 chunks missing
    s.request_missing([holder, other], 129, now=5.0)
    assert (100, [30, 31]) in other.asked


def test_unmeasured_peers_get_a_chance():
    known, new = FakePeer("known", 300_000), FakePeer("new", None)
    s = pieces([known, new])
    s.request_missing([known, new], 129, now=1.0)
    assert len(new.pending) == cfg.peers.min_pieces


def test_a_peer_too_slow_again_and_again_is_hung_up_on(monkeypatch):
    monkeypatch.setattr(cfg.peers, "kick_slow", 3)
    slow, good = FakePeer("slow", 1_000), FakePeer("good", 900_000)
    s = pieces([slow, good])
    for _ in range(3):
        s.too_slow(slow)
    assert slow.closed and not good.closed


def test_the_source_s_own_clock_tells_a_pause_from_late_news():
    def stall(made_gap):
        s = Stall(since=0.0, piece=13, edge=12, received=0)
        s.update([SimpleNamespace(have={12}, choked=False, pending={})], 12, 13, 9.0)
        return s.cause(0, 9, 900, 1.0, made_gap)

    assert stall(1.1).startswith("late news")  # made on time, a piece a second
    assert stall(8.5).startswith("emitter")  # the source itself paused
    assert stall(None).startswith("emitter")  # no timestamps: as before


def test_slow_peers_get_few_chunk_requests_at_once():
    fast, slow, new = (
        FakePeer("f", 1 << 20),
        FakePeer("s", 1 << 13),
        FakePeer("n", None),
    )
    s = pieces([fast, slow, new])
    s.request_missing([fast, slow, new], 129, now=1.0)
    assert fast.inflight_cap == 2 + 128  # 2 s of 1 MiB/s in 16 KiB chunks
    assert slow.inflight_cap == 2 + 1 and new.inflight_cap == 2  # 2 s of 8 KiB/s


def test_a_slow_peer_is_not_waited_on_just_because_it_is_slow():
    holder, other = FakePeer("holder", 20_000), FakePeer("other", 900_000)
    s = pieces([holder, other])
    holder.pending[100] = 0.0  # 1 s ago: on time for it, but 45x faster elsewhere
    s.request_missing([holder, other], 129, now=1.0)
    assert (100, list(range(32))) in other.asked


def test_a_fast_holder_is_left_alone():
    holder, other = FakePeer("holder", 900_000), FakePeer("other", 800_000)
    s = pieces([holder, other])
    holder.pending[100] = 0.0
    s.request_missing([holder, other], 129, now=0.4)
    assert not [a for a in other.asked if a[0] == 100]


def test_the_pace_is_measured_all_along_and_bursts_wash_out():
    calls = []
    s = Pace(SimpleNamespace(content_len=1, bitrate=1))
    feed = lambda i, ts: s.note(i, ts) and calls.append(s.piece_secs)
    for i in range(20, 40):  # we join as the source catches up: a burst
        feed(i, 39 + (i - 20) / 50)
    for i in range(40, 45):
        feed(i, i)
    assert s.piece_secs < 0.5 and len(calls) == 1  # first measure: off
    for i in range(45, 110):  # a minute later the burst is out of the window
        feed(i, i)
    assert abs(s.piece_secs - 1.0) < 0.01 and len(calls) == 1


class Conn:
    def __init__(self, name, got):
        self.addr, self.got_bytes, self.since, self.kicked = (name, 1), got, 0.0, 0
        self.have, self.choked, self.pending = {1}, False, {}
        self.is_emitter = self.incoming = False

    def kick(self):
        self.kicked += 1


def test_a_stuck_edge_reconnects_a_few_first_and_the_rest_only_if_they_help():
    peers = [Conn(f"p{i}", got) for i, got in enumerate([50, 900, 10, 700, 5, 990])]
    peers[-1].is_emitter = True  # the one we get most from, and never reconnected
    t = SimpleNamespace(content_id="ab" * 20)
    conns = Connections(SimpleNamespace(infohash=bytes(20)), [], None, None)
    s = Stalls(
        t,
        None,
        SimpleNamespace(next=13),
        {p.addr: p for p in peers},
        conns.reconnect,
        0.0,
    )
    s.emitted_any = True
    s.current = Stall(since=0.0, piece=13, edge=12, received=0)
    s.current.still = 20.0
    s.watch(peers, 12, 20.0, 1.0)
    assert [p.kicked for p in peers] == [0, 1, 0, 1, 0, 0]  # the two we get most from
    s.current.stale_jump = 30  # they came back with the edge further on
    s.watch(peers, 42, 22.0, 1.0)
    assert [p.kicked for p in peers] == [1, 1, 1, 1, 1, 0]


def test_the_emitter_is_never_hung_up_on_for_being_slow():
    emitter, fast, slow = (FakePeer(n, 0) for n in ("emitter", "fast", "slow"))
    emitter.is_emitter = True
    for p, got in ((emitter, 900), (fast, 500), (slow, 10)):
        p.since, p.got_bytes = 0.0, got
    s = pieces([emitter, fast, slow])
    emitter.slow = cfg.peers.kick_slow
    s.too_slow(emitter)
    assert not emitter.closed


def real_peer():
    from aceclient.peer import Peer

    return Peer(SimpleNamespace(t=SimpleNamespace(n_chunks=32)), ("x", 1))


def test_an_idle_peer_keeps_its_speed_and_a_mute_one_is_slow():
    p = real_peer()
    for t in range(10):
        p.deliveries.append((100.0 + t / 10, 100_000))
    p.got_bytes = 1_000_000
    fast = p.rate(101.0)
    assert fast == 1_000_000  # 1 MB over the 1 s it took
    assert p.rate(200.0) == fast  # nothing asked of it since: not slow
    q = real_peer()
    q.pending[7] = 200.0
    assert q.rate(202.0) is None  # just asked: unknown yet
    assert q.rate(200.0 + cfg.peers.rate_window + 1) == 0.0  # asked, and nothing


def test_a_piece_late_on_two_peers_is_asked_of_a_third():
    a, b, c = FakePeer("a", None), FakePeer("b", None), FakePeer("c", 500_000)
    s = pieces([a, b, c])
    a.pending[100], b.pending[100] = 0.0, 1.0  # both asked, neither delivers
    s.request_missing([a, b, c], 129, now=10.0)
    assert c.asked[0][0] == 100


def test_the_window_covers_the_cushion_at_the_measured_pace():
    s = pieces([])
    want = cfg.stream.start_behind + cfg.peers.backlog
    s.secs = lambda: 0.4  # short pieces: more of them
    assert s.window() == math.ceil(want / 0.4)
    s.secs = lambda: 2.0
    assert s.window() == math.ceil(want / 2.0)


def test_the_forwarded_port_is_renewed_at_half_the_lifetime_granted(monkeypatch):
    import struct

    from aceclient import listen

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
