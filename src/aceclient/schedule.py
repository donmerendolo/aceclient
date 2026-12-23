"""Which piece to ask of which peer, and putting pieces together from chunks."""

import logging
import math
import mmap
import time

from .config import cfg
from .net import hostport
from .wire import valid_chunk

log = logging.getLogger("ace")

# pieces are shared out as the official engine does: each peer gets pieces in
# proportion to how fast it has been delivering lately. BACKLOG: seconds of a
# peer's speed kept requested from it, enough to cover the time a request takes
# to come back (well under a second); more only leaves pieces stuck on a peer
# that slows down, and its HAVEs behind them
BACKLOG = 2.0
REQUEST_TIMEOUT = 10.0  # give a requested piece to someone else after this
MIN_PIECES = 1  # pieces any peer may have requested (new ones included)
# chunk requests any peer may have out at once; past it, as many as it delivers
# in BACKLOG seconds (up to peer.MAX_INFLIGHT)
MIN_INFLIGHT = 2
# the piece due next, after URGENT_MIN seconds, is asked of a second peer too
# when what is left of it would take URGENT_FACTOR times longer on its peer
# than on the best other one, or it is taking that many times longer than its
# peer usually does; the later one is cancelled
URGENT_FACTOR = 2.0
URGENT_MIN = 0.5
# a peer this many times too slow in a row (timed out, or lost to another) is
# hung up on, if others have pieces; 0: never
KICK_SLOW = 10

BAD_PIECES = 2  # pieces a peer is shown to have sent bad data in: hung up on
MAX_WINDOW = 512  # cap on pieces requested ahead of the playhead
MAX_STRIKES = 1024  # distinct IPs tracked in strikes at most


class Pieces:
    """The pieces between the playhead and the live edge: requested of peers in
    proportion to their speed, chased on another peer when the next one is late,
    and assembled from their chunks.

    connected: the swarm's peers (shared, by address); secs: seconds per piece, as
    best known; on_piece(idx, piece, ts): called with every verified piece."""

    def __init__(self, t, connected, secs, on_piece, ban=None):
        self.t, self.connected, self.secs, self.on_piece = t, connected, secs, on_piece
        self.ban = ban or (lambda peer: None)  # hang up on it and keep it away
        self.chunks, self.done = {}, {}  # idx -> {chunk: (data, peer)}, idx -> content
        # pieces whose signature didn't check out, as they came ({chunk: (data,
        # peer)}): kept until a good copy shows which chunks were wrong
        self.bad_copies = {}
        self.strikes = {}  # IP -> pieces it was shown to have sent bad data in
        self.next = None  # next piece to write out
        self.urgent = None  # (idx, since) for the current playhead piece
        self.received = 0  # bytes of chunk data received

    def got_chunk(self, peer, idx, chunk, data, ts=0.0):
        """Store a requested chunk; returns True when it completed a piece."""
        if idx not in peer.pending or not valid_chunk(self.t, chunk, data):
            return False
        parts = self.chunks.setdefault(idx, {})
        # a peer re-sending the same chunk must not inflate its rate or byte count;
        # a second peer that we also asked (chasing a late piece) still gets credit
        if chunk in parts and parts[chunk][1] is peer:
            return False
        now = time.monotonic()
        self.received += len(data)
        peer.got_chunks += 1
        peer.got_bytes += len(data)
        peer.delivered(now, len(data))
        parts.setdefault(chunk, (data, peer))  # a second copy doesn't replace it
        if len(parts) < self.t.n_chunks:
            return False
        # in memory of its own, not the heap's: it goes back to the system as soon as
        # nothing uses the piece, whatever else is in the heap
        piece = mmap.mmap(-1, self.t.piece_len)
        for c in range(self.t.n_chunks):
            piece.write(parts[c][0])
        senders = {p for _, p in parts.values()}
        del self.chunks[idx]
        peer.forget(idx)
        good = self.t.verify(piece)
        for p in self.connected.values():
            if idx in p.pending:  # it was asked as well, and the other won
                asked_at = p.pending[idx]
                p.forget(idx, cancel=True)
                # losing a chase asked milliseconds ago is not being slow
                if good and now - asked_at >= URGENT_MIN:
                    self.too_slow(p)
        if good:
            peer.slow = 0
            # a view: the same bytes are kept to upload, and for viewers (Output)
            self.done[idx] = memoryview(piece)[: self.t.content_len]
            self.on_piece(idx, piece, ts)
            if (bad := self.bad_copies.pop(idx, None)) is not None:
                self.compare(idx, bad, piece)
        else:
            self.bad_piece(idx, parts, senders)
        return True

    def bad_piece(self, idx, parts, senders):
        """A piece whose signature doesn't check out: dropped, and asked for again
        (it is needed anyway), now whole of one peer only (see request_missing).
        All from one peer: that one sent bad data, no doubt, and isn't asked for
        it again. From several, the signature only says the whole is wrong: the
        chunks are kept until a good copy comes, and then the ones that differ
        name who sent them (compare). Each attempt from one peer either names it
        or brings the good copy, so the same mix never comes back."""
        names = ", ".join(hostport(p.addr) for p in senders)
        log.warning(
            "%s: bad signature on piece %d from %s",
            self.t.content_id[:8],
            idx,
            names,
        )
        self.bad_copies.setdefault(idx, parts)  # the first mix is enough to tell
        if len(senders) == 1:
            (p,) = senders
            p.have.discard(idx)
            self.strike(p, idx)

    def compare(self, idx, bad, good):
        """A good copy of a piece that came bad: each peer that sent a chunk
        that differs sent bad data, no guessing."""
        size = self.t.chunk_len
        for p in {
            p
            for c, (data, p) in bad.items()
            if data != good[c * size : c * size + len(data)]
        }:
            self.strike(p, idx)

    def strike(self, p, idx):
        """p was shown to have sent bad data in piece idx. Once is a warning; a
        second piece, and it is hung up on and kept away (as BitTornado, inside
        the official engine, hangs up on a peer once it had a hand in a second
        bad piece)."""
        pieces = self.strikes.setdefault(p.addr[0], set())
        while len(self.strikes) > MAX_STRIKES:
            del self.strikes[next(iter(self.strikes))]
        if idx in pieces:
            return
        pieces.add(idx)
        n = len(pieces)
        log.warning(
            "%s: %s:%d sent bad data in piece %d (%d piece%s so far)%s",
            self.t.content_id[:8],
            *p.addr,
            idx,
            n,
            "" if n == 1 else "s",
            ": hanging up on it" if n >= BAD_PIECES else "",
        )
        if n >= BAD_PIECES:
            self.ban(p)

    def window(self):
        """Pieces ahead of the playhead we request: the cushion viewers start with
        (all asked for at once when a channel opens), plus what peers are asked
        to have in hand; as many pieces as that takes at the measured pace."""
        secs = cfg.stream.start_behind + BACKLOG
        return min(MAX_WINDOW, max(1, math.ceil(secs / self.secs())))

    def request_missing(self, peers, newest, now, *, probe=None, starting=False):
        """Ask peers for missing pieces in the window. `probe`: a single live-edge
        piece requested alongside `next` while calibrating startup (disables
        full-window requests). `starting`: the start may still move back, further
        than the window at a wrong declared pace: `p.have` is not pruned."""
        window = self.window()
        for d in (self.chunks, self.done, self.bad_copies):
            for i in [i for i in d if i < self.next]:
                del d[i]
        for p in peers:
            timed_out = False
            for i, t0 in list(p.pending.items()):
                if i < self.next:
                    p.forget(i, cancel=True)
                elif now - t0 > REQUEST_TIMEOUT:
                    p.forget(i, cancel=True)
                    timed_out = True
            # once however many timed out: they were asked for together, and a cut
            # of our own network makes all of them late at the same time
            if timed_out:
                self.too_slow(p)
            if probe is None and not starting:
                for i in [i for i in p.have if i < self.next - window]:
                    p.have.discard(i)
        # as the official engine: each peer gets pieces in proportion to how fast
        # it has been delivering, and each piece goes to the peer that should have
        # it soonest. Peers not measured yet are taken to be as fast as the
        # middle one, so they get the chance to show what they do.
        rates = {p: p.rate(now) for p in peers}
        known = sorted(r for r in rates.values() if r)
        guess = known[len(known) // 2] if known else 1.0
        piece = self.t.piece_len

        def speed(p):
            r = rates[p]
            return guess if r is None else max(r, 1.0)

        def limit(p):
            r = rates[p]
            if r is None:
                return MIN_PIECES
            return max(MIN_PIECES, math.ceil(r * BACKLOG / piece))

        def eta(p):  # seconds until it would have delivered one more piece
            return (len(p.pending) + 1) * piece / speed(p)

        def can_give(p, i):
            return not p.choked and i in p.have

        # chunk requests out per peer: `backlog` seconds of its speed, as the
        # official engine (2 + 4 s worth); unmeasured ones start at the minimum
        for p in peers:
            r = rates[p] or 0.0
            p.inflight_cap = MIN_INFLIGHT + math.ceil(r * BACKLOG / self.t.chunk_len)
            p.pump()

        # the piece due next (or the startup probe once next is in hand), late
        # on its peer: ask another one too (priority, past the limits); whichever
        # delivers later is cancelled. If that one is late too, a third, and so
        # on: one more each time the last one asked falls behind, so a peer that
        # never delivers can't hold the stream up.
        i = self.next if self.next not in self.done else probe
        holders = [p for p in peers if i is not None and i in p.pending]
        if i == self.next and i is not None:
            if self.urgent is None:
                self.urgent = (i, min((p.pending[i] for p in holders), default=now))
            elif self.urgent[0] != i:
                self.urgent = (i, now)
        if i is not None and i not in self.done and holders:
            holder = max(holders, key=lambda p: p.pending[i])  # the last one asked
            got = self.chunks.get(i, {})
            missing = [c for c in range(self.t.n_chunks) if c not in got]
            others = [p for p in peers if p not in holders and can_give(p, i)]
            if missing and others:
                best = min(others, key=eta)
                left = len(missing) * self.t.chunk_len
                # what it still takes there, against what it would take elsewhere,
                # or against what that peer itself usually takes
                there = left / rates[holder] if rates[holder] else math.inf
                elsewhere = left / speed(best)
                # measure from when this piece became the playhead (not when it
                # was queued behind earlier pieces in a startup burst)
                since = (
                    max(holder.pending[i], self.urgent[1])
                    if i == self.next and self.urgent is not None
                    else holder.pending[i]
                )
                waited = now - since
                usual = self.urgent_after(holder, i, now, rates[holder])
                if waited > URGENT_MIN and (
                    there > URGENT_FACTOR * elsewhere or waited > usual
                ):
                    log.debug(
                        "%s: piece %d late on %s:%d, asking %s:%d too",
                        self.t.content_id[:8],
                        i,
                        *holder.addr,
                        *best.addr,
                    )
                    if i in self.bad_copies:  # came bad once: whole, one peer
                        self.chunks.pop(i, None)
                        for h in holders:
                            h.forget(i, cancel=True)
                        best.request(i, first=True)
                    else:
                        best.request(i, missing, first=True)
        busy = {i for p in peers for i in p.pending}
        if probe is not None:
            wanted = [self.next]
            if probe != self.next:
                wanted.append(probe)
        else:
            wanted = range(self.next, min(self.next + window, newest + 1))
        for i in wanted:
            if i in self.done or i in busy:
                continue
            cands = [p for p in peers if can_give(p, i) and len(p.pending) < limit(p)]
            if cands:
                if i in self.bad_copies:  # came bad once: whole, one peer
                    self.chunks.pop(i, None)
                min(cands, key=lambda p: (eta(p), len(p.pending))).request(i)
                busy.add(i)

    def urgent_after(self, p, i, now=None, r=None):
        """How long piece i may take on peer p, by p's own standard, before it is
        asked of another too: urgent_factor times what p takes for it (its speed,
        and the pieces asked of it before). Unmeasured: a piece's duration."""
        if r is None:
            r = p.rate(time.monotonic() if now is None else now)
        if r:
            ahead = sum(1 for j, t in p.pending.items() if t < p.pending[i]) + 1
            usual = ahead * self.t.piece_len / r
        else:
            usual = self.secs()
        return max(URGENT_MIN, URGENT_FACTOR * usual)

    def too_slow(self, p):
        """Pieces timed out on it, or another peer delivered one first."""
        p.slow += 1
        kick = KICK_SLOW
        if not kick or p.slow < kick or p.is_emitter:
            return
        if not p.writer or p.writer.is_closing():
            return
        # a peer hung up on stays in connected until its task ends: it doesn't
        # count, or several slow at once would each be closed on account of the rest
        others = [
            q
            for q in self.connected.values()
            if q is not p
            and q.have
            and not q.choked
            and q.writer
            and not q.writer.is_closing()
        ]
        if others:
            log.info(
                "%s: hanging up on %s:%d, too slow %d times in a row",
                self.t.content_id[:8],
                *p.addr,
                p.slow,
            )
            p.writer.close()
