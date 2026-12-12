"""Monte Carlo of the download scheduler against stochastic peers.

What decides is aceclient's own code: Peer (requests, pipelining, speed) and
Pieces (which piece to ask of whom, chasing late ones, putting them together),
run on a simulated clock.
Around it, a model of everything else:

- the emitter makes a piece every `piece_secs` (with jitter, and pauses after
  which it sends what it held back all at once);
- each peer has a piece `lag` seconds after the emitter made it, and serves our
  requests one chunk at a time, first come first served, at an upload speed
  that switches between a good and a bad state (a two-state Markov chain:
  congestion that comes and goes), with `rtt` of latency;
- peers choke and unchoke us at random (exponential times), dropping our
  requests, and some say they have pieces they never send;
- the viewer starts `start_behind` seconds behind the edge, once it has those
  seconds in hand, and plays a piece every `piece_secs`; when the next piece
  isn't there it stalls, and resumes with `rebuffer` seconds in hand.

    uv run python contrib/simulate.py [--runs N] [--minutes M] [--only NAME...]

Prints, per scenario and settings: seconds until the viewer starts (the whole
run if it never does), stalls per hour, seconds stalled per hour,
bytes downloaded beyond what was played (duplicates), and peers hung up on.
"""

import argparse
import collections
import concurrent.futures
import dataclasses
import math
import random
import statistics
import struct
import time
from types import SimpleNamespace

from aceclient import peer as peer_mod
from aceclient import schedule
from aceclient.config import cfg
from aceclient.peer import CANCEL, REQUEST, Peer
from aceclient.schedule import Pieces

CHUNK = 1 << 14
N_CHUNKS = 12  # 192 KiB pieces
PIECE_SECS = 0.4  # ~3.9 Mbit/s
BITRATE = CHUNK * N_CHUNKS / PIECE_SECS  # bytes/s the stream needs
DT = 0.01


class Clock:
    now = 0.0

    def __call__(self):
        return self.now


clock = Clock()
DEFAULTS = {k: dataclasses.replace(v) for k, v in vars(cfg).items()}


@dataclasses.dataclass
class Kind:
    """A kind of peer. Speeds are in multiples of the stream's bitrate."""

    good: float = 2.0  # upload speed to us when it isn't congested
    bad: float = 0.2  # ... and when it is
    good_secs: float = 30.0  # mean time in each state
    bad_secs: float = 3.0
    lag: tuple = (0.3, 1.5)  # seconds behind the emitter: uniform in this range
    rtt: float = 0.08
    unchoked_secs: float = math.inf  # mean time until it chokes us
    choked_secs: float = 10.0
    liar: bool = False  # says it has pieces and never sends them
    emitter: bool = False


@dataclasses.dataclass
class Scenario:
    name: str
    peers: list  # [(Kind, how many)]
    pause_every: float = math.inf  # mean seconds between emitter pauses
    pause_secs: float = 0.0  # mean length of a pause
    jitter: float = 0.05  # of each piece's making time, in seconds
    start_behind: float = 8.0
    rebuffer: float = 2.0


class Writer:
    """Where a Peer writes its messages: they reach the remote model."""

    def __init__(self, remote):
        self.remote = remote
        self.transport = self  # Peer.send asks whether it is closing

    def is_closing(self):
        return self.remote.hung_up

    def write(self, msg):
        kind = msg[4]
        req = struct.unpack(">QH", msg[5:15])
        if kind == REQUEST:
            self.remote.arriving.append((clock.now + self.remote.kind.rtt / 2, req))
        elif kind == CANCEL:
            self.remote.cancelled.add(req)

    def close(self):
        self.remote.hung_up = True


class Remote:
    """The other end of one connection."""

    def __init__(self, kind, rng):
        self.kind, self.rng = kind, rng
        self.lag = rng.uniform(*kind.lag) if not kind.emitter else 0.0
        self.good = True
        self.flip_at = rng.expovariate(1 / kind.good_secs)
        self.choked = False
        self.choke_at = (
            rng.expovariate(1 / kind.unchoked_secs)
            if kind.unchoked_secs < math.inf
            else math.inf
        )
        self.arriving = collections.deque()  # (when it gets there, request)
        self.queue = collections.deque()  # requests it holds
        self.cancelled = set()
        self.serving, self.left = None, 0.0
        self.sent = collections.deque()  # (when it reaches us, request)
        self.hung_up = False

    def speed(self):
        return (self.kind.good if self.good else self.kind.bad) * BITRATE

    def step(self, now, peer):
        k = self.kind
        if now >= self.flip_at:
            self.good = not self.good
            self.flip_at = now + self.rng.expovariate(
                1 / (k.good_secs if self.good else k.bad_secs)
            )
        if now >= self.choke_at:  # requests die with a choke, as in BitTorrent
            self.choked = not self.choked
            mean = k.choked_secs if self.choked else k.unchoked_secs
            self.choke_at = now + self.rng.expovariate(1 / mean)
            if self.choked:
                self.queue.clear()
                self.serving = None
                self.arriving.clear()
                peer.choked = True
                for idx in list(peer.pending):
                    peer.forget(idx)
            else:
                peer.choked = False
        while self.arriving and self.arriving[0][0] <= now:
            req = self.arriving.popleft()[1]
            if not self.choked:
                self.queue.append(req)
        if k.liar:
            self.queue.clear()
            return
        budget = self.speed() * DT
        while budget > 0:
            if self.serving is None:
                while self.queue and self.queue[0] in self.cancelled:
                    self.cancelled.discard(self.queue.popleft())
                if not self.queue:
                    break
                self.serving, self.left = self.queue.popleft(), CHUNK
            use = min(budget, self.left)
            self.left -= use
            budget -= use
            if self.left <= 0:
                self.sent.append((now + k.rtt / 2, self.serving))
                self.serving = None


class Sim:
    def __init__(self, sc, seed, minutes):
        self.sc, self.rng, self.end = sc, random.Random(seed), minutes * 60.0
        clock.now = 0.0
        # the emitter's schedule: a piece every piece_secs; during a pause it
        # holds them back, and at its end it sends them all at once
        made, n = [], int(self.end / PIECE_SECS) + 200
        pauses, t = [], 0.0
        while sc.pause_every < math.inf and t < self.end:
            t += self.rng.expovariate(1 / sc.pause_every)
            d = self.rng.expovariate(1 / sc.pause_secs)
            pauses.append((t, t + d))
            t += d
        j = 0
        for k in range(n):
            at = (k + 1) * PIECE_SECS
            while j < len(pauses) and pauses[j][1] < at:
                j += 1
            if j < len(pauses) and pauses[j][0] <= at:
                at = pauses[j][1]
            made.append(at + abs(self.rng.gauss(0, sc.jitter)))
        made.sort()  # jitter can't reorder what the emitter makes
        self.pauses = pauses
        self.made = made
        self.t = SimpleNamespace(
            piece_len=CHUNK * N_CHUNKS,
            chunk_len=CHUNK,
            n_chunks=N_CHUNKS,
            content_len=CHUNK * N_CHUNKS,
            content_id="ab" * 20,
            verify=lambda piece: True,
        )
        self.s = Pieces(self.t, {}, lambda: PIECE_SECS, lambda idx, piece, ts: None)
        self.s.next = 0
        self.swarm = SimpleNamespace(t=self.t, pieces=self.s)  # what a Peer sees
        self.kinds = [k for k, n in sc.peers for _ in range(n)]
        self.links = {}  # addr -> (Peer, Remote)
        self.back_at = {}  # addr -> when it is reconnected after a hang-up
        for i in range(len(self.kinds)):
            self.connect(i)
        self.kicks = 0
        self.data = bytes(CHUNK)

    def connect(self, i):
        kind = self.kinds[i]
        addr = (f"p{i}", 1)
        remote = Remote(kind, self.rng)
        p = Peer(self.swarm, addr)
        p.writer = Writer(remote)
        p.since, p.choked = clock.now, False
        if kind.emitter:
            p.info[b"u"] = 1
        self.links[addr] = (p, remote)
        self.s.connected[addr] = p

    def have(self, remote, upto_time):
        """Pieces the remote has by now (only the recent ones matter)."""
        lag = remote.lag
        made = self.made
        hi = bisect_right(made, upto_time - lag)
        return hi - 1  # newest piece index it has, -1 if none

    def run(self):
        s, sc = self.s, self.sc
        # start: start_behind seconds behind the newest piece, once there is one
        warm = sc.start_behind + 5.0
        clock.now = warm
        newest = bisect_right(self.made, clock.now) - 1
        s.next = max(0, newest - round(sc.start_behind / PIECE_SECS))
        first = s.next
        played = first  # next piece the viewer plays
        play_at = None  # when the viewer plays it; None: buffering
        stalls, stalled, stall_from = 0, 0.0, None
        written = first  # next piece aceclient hands over
        started = None  # when the viewer first played
        last_sched = -1.0
        while clock.now < self.end:
            now = clock.now = round(clock.now + DT, 6)
            for addr, (p, r) in list(self.links.items()):
                if r.hung_up:
                    self.kicks += 1
                    del self.links[addr], s.connected[addr]
                    self.back_at[addr] = now + 10.0
                    continue
                top = self.have(r, now)
                for i in range(max(s.next, top - 40), top + 1):
                    p.have.add(i)
                r.step(now, p)
                while r.sent and r.sent[0][0] <= now:
                    idx, c = r.sent.popleft()[1]
                    p.inflight.discard((idx, c))
                    s.got_chunk(p, idx, c, self.data)
                    p.pump()
            for addr, at in list(self.back_at.items()):
                if now >= at:
                    del self.back_at[addr]
                    self.connect(int(addr[0][1:]))
            while written in s.done:
                del s.done[written]
                written += 1
                s.next = written
            if now - last_sched >= 0.1:
                last_sched = now
                peers = [p for p, _ in self.links.values()]
                tops = [max(p.have) for p in peers if p.have]
                if tops:
                    s.request_missing(peers, max(tops), now)
            # the viewer
            have_secs = (written - played) * PIECE_SECS
            if play_at is None:
                if have_secs >= (
                    sc.rebuffer if stall_from is not None else sc.start_behind
                ):
                    if stall_from is not None:
                        stalled += now - stall_from
                        stall_from = None
                    play_at = now
                    started = started or now
            elif now >= play_at:
                if played < written:
                    played += 1
                    play_at += PIECE_SECS
                else:
                    stalls += 1
                    stall_from, play_at = now, None
        if stall_from is not None:
            stalled += clock.now - stall_from
        hours = (self.end - warm) / 3600
        needed = (written - first) * self.t.piece_len
        return {
            "start s": (started or clock.now) - warm,  # never started: the whole run
            "stalls/h": stalls / hours,
            "stalled s/h": stalled / hours,
            "dup %": 100 * (s.received / needed - 1) if needed else math.nan,
            "kicks/h": self.kicks / hours,
        }


def bisect_right(a, x):
    lo, hi = 0, len(a)
    while lo < hi:
        mid = (lo + hi) // 2
        if x < a[mid]:
            hi = mid
        else:
            lo = mid + 1
    return lo


EMITTER = Kind(good=3.0, bad=1.0, good_secs=60, bad_secs=5, rtt=0.06, emitter=True)
GOOD = Kind()
SLOW = Kind(good=0.3, bad=0.05)
FLAKY = Kind(good=2.0, bad=0.02, good_secs=8, bad_secs=4)
CHOKY = Kind(unchoked_secs=20, choked_secs=15)
FAR = Kind(rtt=0.4, lag=(1.0, 3.0))
LIAR = Kind(liar=True)

SCENARIOS = [
    Scenario("emitter alone, roomy", [(EMITTER, 1)]),
    Scenario(
        "emitter alone, tight", [(dataclasses.replace(EMITTER, good=1.15, bad=0.6), 1)]
    ),
    Scenario("emitter + good peers", [(EMITTER, 1), (GOOD, 6)]),
    Scenario(
        "tight emitter + mixed peers",
        [(dataclasses.replace(EMITTER, good=1.1, bad=0.5), 1), (GOOD, 3), (SLOW, 4)],
    ),
    Scenario("no emitter, flaky peers", [(FLAKY, 8)]),
    Scenario("no emitter, many slow", [(SLOW, 12), (GOOD, 1)]),
    Scenario("choking peers", [(EMITTER, 1), (CHOKY, 8)]),
    Scenario("far peers (rtt 400 ms)", [(FAR, 8)]),
    Scenario("liars among good peers", [(LIAR, 3), (GOOD, 4)]),
    Scenario(
        "liars, tight emitter",
        [(dataclasses.replace(EMITTER, good=1.2, bad=0.6), 1), (LIAR, 4), (SLOW, 4)],
    ),
    Scenario(
        "emitter pauses 4 s", [(EMITTER, 1), (GOOD, 4)], pause_every=60, pause_secs=4
    ),
    Scenario(
        "emitter pauses 10 s", [(EMITTER, 1), (GOOD, 4)], pause_every=120, pause_secs=10
    ),
]

# the scheduler's constants to compare: name -> {name in schedule.py: value}
VARIANTS = {
    "default": {},
    "no urgent": {"URGENT_MIN": 1e9},
    "urgent x1.5": {"URGENT_FACTOR": 1.5},
    "urgent x4": {"URGENT_FACTOR": 4.0},
    "backlog 4 (old)": {"BACKLOG": 4.0},
    "backlog 8": {"BACKLOG": 8.0},
    "never kick": {"KICK_SLOW": 0},
}
CONSTANTS = {k: getattr(schedule, k) for v in VARIANTS.values() for k in v}


def one(args):
    sc, variant, seed, minutes = args
    time.monotonic = clock  # the scheduler's clock (only in the worker processes)
    for section, values in DEFAULTS.items():  # a worker runs many variants
        setattr(cfg, section, dataclasses.replace(values))
    for name, value in (CONSTANTS | VARIANTS[variant]).items():
        setattr(schedule, name, value)
    return Sim(sc, seed, minutes).run()


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--runs", type=int, default=12, help="seeds per scenario")
    ap.add_argument("--minutes", type=float, default=10, help="simulated per run")
    ap.add_argument("--only", nargs="*", help="scenarios whose name has this")
    ap.add_argument("--variants", nargs="*", default=list(VARIANTS))
    a = ap.parse_args()
    peer_mod.log.disabled = True
    scs = [sc for sc in SCENARIOS if not a.only or any(o in sc.name for o in a.only)]
    jobs = [
        (sc, v, seed, a.minutes)
        for sc in scs
        for v in a.variants
        for seed in range(a.runs)
    ]
    with concurrent.futures.ProcessPoolExecutor() as pool:
        results = list(pool.map(one, jobs, chunksize=1))
    by = collections.defaultdict(list)
    for (sc, v, _, _), r in zip(jobs, results, strict=True):
        by[sc.name, v].append(r)
    keys = list(results[0])
    for sc in scs:
        print(f"\n== {sc.name}")
        print(f"   {'':<16}" + "".join(f"{k:>16}" for k in keys))
        for v in a.variants:
            rs = by[sc.name, v]
            cells = []
            for k in keys:
                xs = [r[k] for r in rs if not math.isnan(r[k])] or [math.nan]
                m = statistics.fmean(xs)
                se = statistics.stdev(xs) / math.sqrt(len(xs)) if len(xs) > 1 else 0
                cells.append(f"{m:>9.1f} ±{se:<5.1f}")
            print(f"   {v:<16}" + "".join(f"{c:>16}" for c in cells))


if __name__ == "__main__":
    main()
