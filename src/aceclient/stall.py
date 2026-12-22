"""Stalls: the video stopping, why it did, and reconnecting to tell stale
connections from a stopped emitter."""

import collections
import dataclasses
import logging

from . import collect
from .config import cfg

log = logging.getLogger("ace")

# seconds after reconnecting in which a jump of the edge means stale connections
RECONNECT_WINDOW = 5.0
# no progress for this long (the live edge stuck on every peer): reconnect, and
# then jump ahead (Swarm)
RESYNC = 15.0
# reconnect to this many first (the ones we get most from); only if they come
# back further on are the rest reconnected
RECONNECT_PROBE = 2
STALL_MIN = 2.0  # output gaps shorter than this (or 3 pieces) are jitter


def resync_after(secs):
    """Seconds without progress before reconnecting or resyncing: at least
    RESYNC, scaling with piece duration on slow channels so a single piece
    delay doesn't trigger a resync, capped at dead_after / 2."""
    cap = max(RESYNC, cfg.stream.dead_after / 2)
    return min(max(RESYNC, 3 * secs), cap)


@dataclasses.dataclass
class ReconnectProbe:
    """Progressive reconnect probe during a stall to tell stale connections
    from a stopped emitter: first probe RECONNECT_PROBE peers, then the rest
    if those come back with the live edge further on."""

    edge: int  # live edge when the first probe peers were reconnected
    started_at: float  # monotonic time of that reconnect
    probed: set = dataclasses.field(default_factory=set)  # addresses probed first
    stale_jump: int = 0  # pieces ahead the fresh connections found the edge
    reconnected_all: bool = False  # remaining peers also reconnected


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
    probe: ReconnectProbe | None = None  # active reconnect probe, if any
    emitter: bool = False  # the emitter itself was one of the peers
    told: int = 0  # newest piece peers' MYINFO said exists, that none of them had
    lacking_since: float | None = None  # since when that is so, while it lasts
    lacking: float = 0.0  # longest time it was

    def __post_init__(self):
        self.top_edge, self.edge_moved_at = self.edge, self.since

    def update(self, peers, newest, piece, now):
        self.peers = max(self.peers, len(peers))
        self.emitter |= any(getattr(p, "is_emitter", False) for p in peers)
        told = [n for p in peers if (n := getattr(p, "newest_known", None))]
        # against what any of them has, not the live edge: that leaves out an
        # emitter far ahead of the rest (recorded: it sent the same 27 s
        # 14 times over in 45 s)
        if told and max(told) > max(max(p.have) for p in peers) + 2:
            self.told = max(told)
            self.lacking_since = self.lacking_since or now
            self.lacking = max(self.lacking, now - self.lacking_since)
        else:
            self.lacking_since = None
        if newest > self.top_edge:
            self.top_edge, self.edge_moved_at = newest, now
        self.still = max(self.still, now - self.edge_moved_at)
        # fresh connections tell us right away (their first message lists their
        # pieces) what the stale ones didn't; a stopped emitter that resumes only
        # moves the edge later, and gradually or in a burst of its own
        if (
            self.probe is not None
            and not self.probe.stale_jump
            and now - self.probe.started_at <= RECONNECT_WINDOW
            and newest > self.probe.edge + 2
        ):
            self.probe.stale_jump = newest - self.probe.edge
        self.offered |= any(not p.choked and piece in p.have for p in peers)
        self.asked |= any(piece in p.pending for p in peers)

    def cause(self, received, secs, needed, piece_secs, made_gap=None):
        """Why the output stopped, in a few words. made_gap: the longest gap, by
        the source's clock, between making the pieces around the stall."""
        moved = self.top_edge - self.edge
        rate = (received - self.received) / secs / 1e3
        if not self.peers:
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
        if self.probe and self.probe.stale_jump:
            return (
                f"stale peer connections: the live edge stood still for "
                f"{self.still:.1f}s on the peers we had, and reconnecting found it "
                f"{self.probe.stale_jump} pieces further on"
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
    cause. reconnect(peers, now): hang up on these to reconnect at once;
    changed(stalled): a stall began (True) or ended (False)."""

    def __init__(self, t, pace, pieces, connected, reconnect, now, changed=None):
        self.t, self.pace, self.pieces = t, pace, pieces
        self.connected, self.reconnect = connected, reconnect
        self.changed = changed or (lambda stalled: None)
        self.current = None  # Stall while the output is stopped
        self.took = []  # durations of the stalls since the last status line
        self.edge_gaps = collections.deque(maxlen=60)  # seconds between edge moves
        self.emitted_at = now  # when a piece last went out (opening, before any)
        self.emitted_any = False
        self.edge_at_emit, self.received_at_emit = None, 0

    def emitted(self, now, newest):
        """A piece is about to go out."""
        if self.current:
            self.end(now)
        self.emitted_at, self.emitted_any = now, True
        self.edge_at_emit, self.received_at_emit = newest, self.pieces.received

    def watch(self, peers, newest, now, secs):
        """Start a stall once the output has paused too long; while it lasts,
        note what the peers do, and reconnect to find out about stale ones."""
        if not self.emitted_any:
            return
        if self.current is None and now - self.emitted_at > self.threshold(secs):
            self.current = Stall(
                self.emitted_at,
                self.pieces.next,
                self.edge_at_emit,
                self.received_at_emit,
            )
            self.changed(True)
        s = self.current
        if not s:
            return
        s.update([p for p in peers if p.have], newest, self.pieces.next, now)
        # the edge stuck on every peer can be the emitter, or connections that went
        # stale: peers that stop telling us about new pieces, while a fresh
        # connection to the same peer gets them. Reconnect once to find out.
        # Not all at once: a few first (those we get most from), and the rest only
        # if those come back further on; if they don't, it is the emitter, and
        # the others are better kept.
        if s.probe is None and s.still >= resync_after(secs):
            up = self.reconnectable()
            probe = up[:RECONNECT_PROBE]
            # only a reconnection that happened can find the edge further on:
            # with none (only the emitter, or incoming peers), the emitter
            # resuming is not taken for stale connections
            if probe:
                s.probe = ReconnectProbe(s.top_edge, now, {p.addr for p in probe})
                log.info(
                    "%s: live edge stuck for %.0fs on all %d peers: reconnecting to %d",
                    self.t.content_id[:8],
                    s.still,
                    len(up),
                    len(probe),
                )
                self.reconnect(probe, now)
        elif s.probe is not None and s.probe.stale_jump and not s.probe.reconnected_all:
            rest = [p for p in self.reconnectable() if p.addr not in s.probe.probed]
            s.probe.reconnected_all = True
            if rest:
                log.info(
                    "%s: reconnecting found the edge %d pieces further on: "
                    "reconnecting to the other %d peers too",
                    self.t.content_id[:8],
                    s.probe.stale_jump,
                    len(rest),
                )
                self.reconnect(rest, now)

    def reconnectable(self):
        """Connected peers we may hang up on to reconnect, those we get most from
        first. Never the emitter: nobody has a piece before it does, so its HAVEs
        are the real live edge even while it sends us nothing, and a busy source
        may not take us back. Nor peers that connected to us: we can't call them
        back (they came from a port of their own, not one they listen on), so
        hanging up on them would only lose them."""
        up = [
            p
            for p in self.connected.values()
            if p.since is not None and not p.is_emitter and not p.incoming
        ]
        return sorted(up, key=lambda p: p.got_bytes, reverse=True)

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
        if len(self.edge_gaps) < 20:
            return cushion
        gaps = sorted(g for g in self.edge_gaps if g >= secs / 4)
        # three in four: a long freeze now and then doesn't make it the usual
        usual = gaps[len(gaps) * 3 // 4] if gaps else 0.0
        # but a pause longer than the cushion always counts
        return min(max(STALL_MIN, 3 * secs, 1.5 * usual), cushion)

    def cause(self, now):
        """Why the current stall happened, in a few words."""
        s, secs = self.current, self.pace.secs()
        return s.cause(
            self.pieces.received,
            now - s.since,
            self.t.content_len / secs / 1e3,
            secs,
            self.pace.gap(s.edge, max(s.piece, s.top_edge)),
        )

    def end(self, now):
        """The video is back: say how long it stopped, and why (this line is
        written only now; one that never comes back ends the channel instead)."""
        took = now - self.current.since
        why, piece, self.current = self.cause(now), self.current.piece, None
        self.changed(False)
        self.took.append(took)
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
