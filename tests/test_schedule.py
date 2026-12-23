import math
import time
from types import SimpleNamespace

import fake

from aceclient import schedule
from aceclient.config import cfg
from aceclient.schedule import Pieces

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

    def is_closing(self):  # as its writer
        return self.closed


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
    s.chunks[100] = {c: (b"", holder) for c in range(30)}  # 2 chunks missing
    s.request_missing([holder, other], 129, now=5.0)
    assert (100, [30, 31]) in other.asked


def test_unmeasured_peers_get_a_chance():
    known, new = FakePeer("known", 300_000), FakePeer("new", None)
    s = pieces([known, new])
    s.request_missing([known, new], 129, now=1.0)
    assert len(new.pending) == schedule.MIN_PIECES


def test_a_peer_too_slow_again_and_again_is_hung_up_on(monkeypatch):
    monkeypatch.setattr(schedule, "KICK_SLOW", 3)
    slow, good = FakePeer("slow", 1_000), FakePeer("good", 900_000)
    s = pieces([slow, good])
    for _ in range(3):
        s.too_slow(slow)
    assert slow.closed and not good.closed


def test_many_pieces_late_at_once_count_as_slow_once():
    # our own network cut for a while: everything asked for times out together
    burst = range(100, 100 + schedule.KICK_SLOW + 2)
    late, other = FakePeer("late", 900_000), FakePeer("other", 900_000)
    s = pieces([late, other])
    late.pending = dict.fromkeys(burst, 0.0)
    s.request_missing([late, other], 129, now=schedule.REQUEST_TIMEOUT + 1)
    assert late.slow == 1 and not late.closed


def test_peers_slow_at_the_same_time_are_not_all_hung_up_on():
    a, b = FakePeer("a", 900_000), FakePeer("b", 900_000)
    s = pieces([a, b])
    a.slow = b.slow = schedule.KICK_SLOW - 1
    a.pending, b.pending = {100: 0.0}, {101: 0.0}
    s.request_missing([a, b], 129, now=schedule.REQUEST_TIMEOUT + 1)
    # a is still in connected, but no longer someone to download from
    assert a.closed and not b.closed
    s.too_slow(b)
    assert not b.closed


def test_a_peer_already_hung_up_on_is_not_closed_again():
    closes = []
    slow, good = FakePeer("slow", 1_000), FakePeer("good", 900_000)
    slow.writer = SimpleNamespace(
        close=lambda: closes.append(1), is_closing=lambda: bool(closes)
    )
    s = pieces([slow, good])
    slow.slow = schedule.KICK_SLOW - 1
    s.too_slow(slow)
    s.too_slow(slow)
    assert closes == [1]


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


def test_the_emitter_is_never_hung_up_on_for_being_slow():
    emitter, fast, slow = (FakePeer(n, 0) for n in ("emitter", "fast", "slow"))
    emitter.is_emitter = True
    for p, got in ((emitter, 900), (fast, 500), (slow, 10)):
        p.since, p.got_bytes = 0.0, got
    s = pieces([emitter, fast, slow])
    emitter.slow = schedule.KICK_SLOW
    s.too_slow(emitter)
    assert not emitter.closed


def test_a_piece_late_on_two_peers_is_asked_of_a_third():
    a, b, c = FakePeer("a", None), FakePeer("b", None), FakePeer("c", 500_000)
    s = pieces([a, b, c])
    a.pending[100], b.pending[100] = 0.0, 1.0  # both asked, neither delivers
    s.request_missing([a, b, c], 129, now=10.0)
    assert c.asked[0][0] == 100


def test_the_window_covers_the_cushion_at_the_measured_pace():
    s = pieces([])
    want = cfg.stream.start_behind + schedule.BACKLOG
    s.secs = lambda: 0.4  # short pieces: more of them
    assert s.window() == math.ceil(want / 0.4)
    s.secs = lambda: 2.0
    assert s.window() == math.ceil(want / 2.0)


def test_losing_to_a_bad_piece_is_not_being_slow():
    from aceclient.peer import Peer

    t = fake.transport(verify=lambda piece: False)  # its signature doesn't check out
    swarm = SimpleNamespace(t=t)
    p, other = Peer(swarm, ("p", 1)), Peer(swarm, ("other", 1))
    s = Pieces(t, {p.addr: p, other.addr: other}, lambda: 1.0, lambda *a: None)
    p.pending[8] = other.pending[8] = 0.0
    for c in range(3):
        s.got_chunk(p, 8, c, b"xxxx")
    assert 8 not in s.done and 8 not in p.have
    assert other.slow == 0 and 8 not in other.pending  # asked again later


def bad_piece_setup():
    from aceclient.peer import Peer

    t = fake.transport(verify=lambda piece: b"bad" not in piece[:])
    swarm = SimpleNamespace(t=t)
    p, q = Peer(swarm, ("10.0.0.1", 1)), Peer(swarm, ("10.0.0.2", 1))
    banned = []
    s = Pieces(t, {p.addr: p, q.addr: q}, lambda: 1.0, lambda *a: None, banned.append)
    return s, p, q, banned


def test_a_good_copy_names_who_sent_the_bad_chunks():
    s, p, q, banned = bad_piece_setup()
    # piece 8: two chunks from q, one from p; the whole doesn't check out
    p.pending[8] = q.pending[8] = 0.0
    s.got_chunk(q, 8, 0, b"good")
    s.got_chunk(q, 8, 0, b"xbad")  # a second copy doesn't replace the first
    s.got_chunk(q, 8, 1, b"good")
    s.got_chunk(p, 8, 2, b"xbad")
    assert 8 not in s.done and s.strikes == {}
    # asked again, all of it from q: good, and only p's chunk differs
    q.pending[8] = 0.0
    for c in range(3):
        s.got_chunk(q, 8, c, b"good")
    assert 8 in s.done and s.strikes == {"10.0.0.1": {8}} and banned == []


def test_a_bad_piece_all_from_one_peer_names_it_and_two_ban_it():
    s, p, _, banned = bad_piece_setup()
    for idx in (9, 10):
        p.pending[idx] = 0.0
        for c in range(3):
            s.got_chunk(p, idx, c, b"xbad")
        assert idx not in p.have  # not asked of it again
    assert s.strikes == {"10.0.0.1": {9, 10}} and banned == [p]


def test_a_piece_that_came_bad_is_asked_again_whole_of_one_peer():
    s = pieces([], next_piece=100)
    slow, fast = FakePeer("slow", 1.0), FakePeer("fast", 10_000_000.0)
    s.connected.update({slow.addr: slow, fast.addr: fast})
    s.bad_copies[100] = {}
    slow.pending[100] = 0.0
    s.chunks[100] = {c: (b"", slow) for c in range(5)}
    s.request_missing([slow, fast], 129, now=30.0)  # late on slow
    assert 100 not in slow.pending and 100 not in s.chunks
    assert fast.asked[0] == (100, None)  # all of it, not the missing chunks


def test_a_bad_mix_never_had_again_blames_nobody():
    s, p, q, banned = bad_piece_setup()
    s.next = 9
    p.pending[9] = q.pending[9] = 0.0
    s.got_chunk(p, 9, 0, b"xbad")
    s.got_chunk(q, 9, 1, b"good")
    s.got_chunk(q, 9, 2, b"good")
    s.next = 10  # skipped: no good copy to tell
    s.request_missing([], 9, now=0.0)
    assert s.bad_copies == {} and s.strikes == {} and banned == []


def test_startup_probe_limits_requests_to_next_and_probe_and_chases_probe():
    fast, slow = FakePeer("fast", 1_000_000), FakePeer("slow", 20_000)
    s = pieces([fast, slow], next_piece=100)
    s.request_missing([slow, fast], 129, now=10.0, probe=128)
    asked = [i for p in (fast, slow) for i, _ in p.asked]
    assert set(asked) == {100, 128}  # nothing in between wasted during calibration

    # once next (100) is done, a slow probe (128) gets chased on the fast peer
    s.done[100] = b"v"
    fast.pending.clear()
    fast.asked.clear()
    slow.pending = {128: 0.0}
    s.chunks[128] = {c: (b"", slow) for c in range(30)}
    s.request_missing([slow, fast], 129, now=5.0, probe=128)
    assert (128, [30, 31]) in fast.asked

    # clearing probe resumes normal full-window requests
    s.done.pop(100)
    fast.pending.clear()
    fast.asked.clear()
    s.request_missing([fast], 129, now=6.0)
    assert [i for i, _ in fast.asked] == [100, 101, 102, 103]


def test_queued_piece_just_promoted_to_playhead_is_not_chased_immediately():
    # Regression for 20261216-030127: during a startup burst, piece 101 sat in
    # emitter.pending for 0.8 s behind piece 100. Once 100 completes and 101
    # becomes `next`, 101 must not be chased on another peer until URGENT_MIN
    # has elapsed since promotion.
    emitter, other = FakePeer("emitter", 10_000_000), FakePeer("other", 500_000)
    s = pieces([emitter, other], next_piece=100)
    emitter.pending = {100: 0.0, 101: 0.0}
    s.request_missing([emitter, other], 129, now=0.1)

    # piece 100 finishes at t=0.8; next advances to 101
    s.next = 101
    emitter.pending.pop(100)
    other.asked.clear()
    s.request_missing([emitter, other], 129, now=0.85)
    assert not [a for a in other.asked if a[0] == 101]

    # if 101 truly stalls past URGENT_MIN after promotion, it IS chased
    s.request_missing([emitter, other], 129, now=1.5)
    assert [a for a in other.asked if a[0] == 101]


def test_losing_a_recent_chase_does_not_count_as_too_slow():
    from aceclient.peer import Peer

    t = fake.transport()
    swarm = SimpleNamespace(t=t)
    winner = Peer(swarm, ("w", 1))
    chaser = Peer(swarm, ("c", 1))
    stale = Peer(swarm, ("s", 1))
    s = Pieces(
        t,
        {winner.addr: winner, chaser.addr: chaser, stale.addr: stale},
        lambda: 1.0,
        lambda *a: None,
    )
    now = time.monotonic()
    winner.pending[8] = now - 0.1
    chaser.pending[8] = now - 0.02  # just asked in a chase 20 ms ago
    stale.pending[8] = now - 2.0  # held piece for 2 s without delivering
    for c in range(3):
        s.got_chunk(winner, 8, c, b"xxxx")
    assert 8 in s.done
    assert chaser.slow == 0
    assert stale.slow == 1
