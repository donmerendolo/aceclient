from types import SimpleNamespace

from aceclient.config import cfg
from aceclient.swarm import Stall, Swarm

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

    def request(self, idx, chunks=None):
        self.pending[idx] = 0.0
        self.asked.append((idx, chunks))

    def forget(self, idx, cancel=False):
        self.pending.pop(idx, None)

    def close(self):
        self.closed = True


def swarm(peers, next_piece=100):
    s = SimpleNamespace(
        chunks={},
        done={},
        next=next_piece,
        t=SimpleNamespace(
            piece_len=PIECE, chunk_len=1 << 14, n_chunks=32, content_id="ab" * 20
        ),
        connected={p.addr: p for p in peers},
    )
    s.too_slow = lambda p: Swarm.too_slow(s, p)
    return s


def test_fast_peers_get_more_pieces_and_the_next_one():
    fast, slow = FakePeer("fast", 1_000_000), FakePeer("slow", 50_000)
    s = swarm([fast, slow])
    Swarm.request_missing(s, [slow, fast], 129, now=10.0)
    assert fast.asked[0][0] == 100  # the piece due first goes to the fast one
    assert len(fast.pending) == 8  # 4 s of 1 MB/s in 512 KiB pieces
    assert len(slow.pending) == 1


def test_a_late_piece_is_asked_of_a_second_peer_for_what_is_missing():
    holder, other = FakePeer("holder", 20_000), FakePeer("other", 900_000)
    s = swarm([holder, other])
    holder.pending[100] = 0.0  # asked 5 s ago, still not in
    s.chunks[100] = {c: b"" for c in range(30)}  # 2 chunks missing
    Swarm.request_missing(s, [holder, other], 129, now=5.0)
    assert (100, [30, 31]) in other.asked


def test_unmeasured_peers_get_a_chance():
    known, new = FakePeer("known", 300_000), FakePeer("new", None)
    s = swarm([known, new])
    Swarm.request_missing(s, [known, new], 129, now=1.0)
    assert len(new.pending) == cfg.peers.min_pieces


def test_a_peer_too_slow_again_and_again_is_hung_up_on(monkeypatch):
    monkeypatch.setattr(cfg.peers, "kick_slow", 3)
    slow, good = FakePeer("slow", 1_000), FakePeer("good", 900_000)
    s = swarm([slow, good])
    for _ in range(3):
        Swarm.too_slow(s, slow)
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
    s = swarm([fast, slow, new])
    Swarm.request_missing(s, [fast, slow, new], 129, now=1.0)
    assert fast.inflight_cap == 2 + 256  # 4 s of 1 MiB/s in 16 KiB chunks
    assert slow.inflight_cap == 2 + 2 and new.inflight_cap == 2
