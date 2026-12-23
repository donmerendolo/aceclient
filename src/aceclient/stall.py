"""Stalls: the video stopping, and why it did."""

import collections
import dataclasses
import logging

from . import collect
from .config import cfg

log = logging.getLogger("ace")

# no progress for this long: jump ahead (Swarm)
RESYNC = 15.0
STALL_MIN = 2.0  # output gaps shorter than this (or 3 pieces) are jitter


def resync_after(secs):
    """Seconds without progress before resyncing: at least RESYNC, scaling with
    piece duration on slow channels so a single piece delay doesn't trigger a
    resync, capped at dead_after / 2."""
    cap = max(RESYNC, cfg.stream.dead_after / 2)
    return min(max(RESYNC, 3 * secs), cap)


@dataclasses.dataclass
class Stall:
    """The output stopped: what we saw meanwhile, to say whose fault it was."""

    since: float  # when the last piece went out
    piece: int  # the piece we were waiting for
    edge: int  # live edge then
    received: int  # bytes received then
    peers: int = 0  # most peers with pieces seen meanwhile
    top_edge: int = 0  # furthest live edge seen meanwhile
    edge_moved_at: float = 0.0  # when the live edge last moved forward
    still: float = 0.0  # longest time the live edge stood still meanwhile
    offered: bool = False  # some unchoked peer had the piece at some point
    asked: bool = False  # and we requested it
    emitter: bool = False  # the emitter itself was one of the peers
    told: int = 0  # newest piece peers' MYINFO said exists, that none of them had
    lacking_since: float | None = None  # since when that is so, while it lasts
    lacking: float = 0.0  # longest time it was
    peerless_since: float | None = None  # since when no peer had pieces, while it lasts
    peerless: float = 0.0  # longest time none had

    def __post_init__(self):
        self.top_edge, self.edge_moved_at = self.edge, self.since

    def finish(self, now):
        """Count what is going on up to now: nothing said it ended before."""
        self.still = max(self.still, now - self.edge_moved_at)
        if self.peerless_since is not None:
            self.peerless = max(self.peerless, now - self.peerless_since)
        if self.lacking_since is not None:
            self.lacking = max(self.lacking, now - self.lacking_since)

    def update(self, peers, newest, now):
        """Note what the peers with pieces, maybe none, have now."""
        # before looking at the edge: if it moves now, it stood still until now
        self.finish(now)
        if newest is not None and newest > self.top_edge:
            self.top_edge, self.edge_moved_at = newest, now
        if not peers:
            self.peerless_since = self.peerless_since or now
            self.lacking_since = None
            return
        self.peerless_since = None
        self.peers = max(self.peers, len(peers))
        self.emitter |= any(getattr(p, "is_emitter", False) for p in peers)
        told = [n for p in peers if (n := getattr(p, "newest_known", None))]
        # against what any of them has, not the live edge: that leaves out an
        # emitter far ahead of the rest (recorded: it sent the same 27 s
        # 14 times over in 45 s)
        if told and max(told) > max(max(p.have) for p in peers) + 2:
            self.told = max(told)
            self.lacking_since = self.lacking_since or now
        else:
            self.lacking_since = None
        # the piece the output stopped at, even once it is skipped
        self.offered |= any(not p.choked and self.piece in p.have for p in peers)
        self.asked |= any(self.piece in p.pending for p in peers)

    def cause(self, received, secs, needed, piece_secs, made_gap=None):
        """Why the output stopped, in a few words. made_gap: the longest gap, by
        the source's clock, between making the pieces around the stall."""
        moved = self.top_edge - self.edge
        rate = (received - self.received) / secs / 1e3
        if not self.peers or self.peerless >= secs / 2:
            return "no peers: every peer with pieces was gone"
        # their stats say there are newer pieces, and none of them has any: not
        # the emitter. Nor frozen connections, those stats came through them.
        # For most of the stall: they tell a moment before the HAVEs come, too
        if self.lacking >= secs / 2:
            return (
                f"peers: newer pieces existed (up to {self.told}, by the peers' own "
                f"stats), but for {self.lacking:.1f}s none of ours had them "
                f"({self.peers} peers)"
            )
        # the source making nothing: the live edge stands still. (It still looks
        # like a piece "offered" past the edge: sources announce the piece they are
        # filling. And when it resumes it may catch up in a burst, so what counts
        # is how long the edge stood still, not how far it got in the end.)
        if self.still >= max(secs / 2, 3 * piece_secs):
            if made_gap is not None and made_gap < self.still / 2:
                return (
                    f"late news: the live edge stood still for {self.still:.1f}s "
                    f"here, but the source made those pieces on time (its own "
                    f"clock shows no gap over {made_gap:.1f}s): they reached us "
                    f"late, through slow or stale connections ({self.peers} peers)"
                )
            if self.emitter:
                return (
                    f"emitter: the live edge stood still for {self.still:.1f}s, "
                    f"and the emitter itself was one of our {self.peers} peers "
                    f"(a new piece is due every {piece_secs:.1f}s)"
                )
            if self.peers == 1:  # we only see the edge through peers
                return (
                    f"emitter, or our only peer: the live edge stood still for "
                    f"{self.still:.1f}s (a new piece is due every {piece_secs:.1f}s)"
                )
            return (
                f"emitter: the live edge stood still for {self.still:.1f}s on all "
                f"{self.peers} peers (a new piece is due every {piece_secs:.1f}s)"
            )
        if not self.offered:
            return (
                f"peers: the live edge moved {moved} pieces but no unchoked peer "
                f"had piece {self.piece} ({self.peers} peers)"
            )
        return (
            f"download: piece {self.piece} was offered"
            f"{' and asked for' if self.asked else ''} but came late; "
            f"got {rate:.0f} KB/s meanwhile, the stream needs {needed:.0f} KB/s "
            f"({self.peers} peers)"
        )


class Stalls:
    """Watches the output: when it pauses for longer than the channel's usual
    gaps, a Stall is on until a piece goes out again, and it is logged with its
    cause. changed(stalled): a stall began (True) or ended (False)."""

    def __init__(self, t, pace, pieces, now, changed=None):
        self.t, self.pace, self.pieces = t, pace, pieces
        self.changed = changed or (lambda stalled: None)
        self.current = None  # Stall while the output is stopped
        # what is seen since the last piece went out: the current Stall, if the
        # pause gets that long
        self._pending = None
        self.took = []  # durations of the stalls since the last status line
        self.total_stalls, self.total_secs = 0, 0.0  # over, since the channel opened
        self.edge_gaps = collections.deque(maxlen=60)  # seconds between edge moves
        self.emitted_at = now  # when a piece last went out (opening, before any)
        self.emitted_any = False

    def emitted(self, now, newest):
        """A piece is about to go out."""
        if self.current is not None:
            self.end(now)
        elif self._pending is not None and (
            now - self._pending.since > self.threshold(self.pace.secs())
        ):
            # over before watch() saw it: it counts, but changed(True) was never
            # said, so its end isn't either
            self.current = self._pending
            self.end(now, notify=False)
        self.emitted_at, self.emitted_any = now, True
        waiting = self.pieces.next + 1  # for the one after this
        edge = newest if newest is not None else self.pieces.next
        self._pending = Stall(now, waiting, edge, self.pieces.received)

    def watch(self, peers, newest, now, secs):
        """Note what the peers with pieces (maybe none) do since the last piece
        went out, and start a stall once that is too long ago."""
        if not self.emitted_any or self._pending is None:
            return
        self._pending.update(peers, newest, now)
        if self.current is None and now - self._pending.since > self.threshold(secs):
            self.current = self._pending
            self.changed(True)

    def threshold(self, secs):
        """How long the output may pause before it counts as a stall: some
        emitters deliver in bursts every few seconds, which viewers' buffers
        absorb; only pauses well beyond the channel's usual gaps are reported.
        The edge moves a piece at a time even within a burst (milliseconds
        apart, its HAVEs one after another): those moves aren't gaps, or a
        burst of many pieces would hide the pause between bursts (6 s, in a
        recording). Until the rhythm is known, only what the cushion viewers
        start with can't hide counts."""
        cushion = max(STALL_MIN, cfg.stream.start_behind)
        gaps = sorted(g for g in self.edge_gaps if g >= secs / 4)
        # nor do the moves of a single burst (the opening one) tell the rhythm
        if len(self.edge_gaps) < 20 or len(gaps) < 4:
            return cushion
        # three in four: a long freeze now and then doesn't make it the usual
        usual = gaps[len(gaps) * 3 // 4]
        # but a pause longer than the cushion always counts
        return min(max(STALL_MIN, 3 * secs, 1.5 * usual), cushion)

    def cause(self, now):
        """Why the current stall happened, in a few words."""
        s, secs = self.current, self.pace.secs()
        s.finish(now)
        return s.cause(
            self.pieces.received,
            now - s.since,
            self.t.content_len / secs / 1e3,
            secs,
            # from the last piece that went out: the source may have paused while
            # making the next one, announced before it is finished
            self.pace.gap(s.piece - 1, max(s.piece, s.top_edge)),
        )

    def totals(self, now):
        """(stalls, seconds stopped) since the channel opened, with the current one."""
        if self.current is None:
            return self.total_stalls, self.total_secs
        lasting = max(0.0, now - self.current.since)
        return self.total_stalls + 1, self.total_secs + lasting

    def end(self, now, *, notify=True):
        """The video is back: say how long it stopped, and why (this line is
        written only now; one that never comes back ends the channel instead).
        notify: whether changed(True) was said, and so its end is due."""
        took = now - self.current.since
        why, piece = self.cause(now), self.current.piece
        self.current = self._pending = None
        if notify:
            self.changed(False)
        self.took.append(took)
        self.total_stalls += 1
        self.total_secs += took
        jumped = (
            f", going on from piece {self.pieces.next}"
            if self.pieces.next != piece
            else ""
        )
        collect.stall(self.t, took, piece, self.pieces.next, why)
        log.warning(
            "%s: video back after stopping %.1fs at piece %d%s. Cause: %s",
            self.t.content_id[:8],
            took,
            piece,
            jumped,
            why,
        )
