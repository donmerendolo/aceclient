"""The emitter's real pace, from the time it made each piece.

Every PIECE message carries the Unix time the source made that piece. The bitrate
a channel declares can be way off; these stamps give seconds per piece as it is,
and show whether a pause was the source's or ours."""

import itertools
import math
import time

from .config import cfg

PACE_SPAN = 2.0  # seconds of the source's piece times needed to measure its pace
# seconds of the source's own clock the pace is measured over (time between the
# pieces it makes: a burst and the pause before it even out)
PACE_WINDOW = 60.0
# floor on seconds/piece: prevents a crafted bitrate or timestamps from blowing
# up piece windows, upload stores, and viewer backlogs into millions of pieces
MIN_PIECE_SECS = 0.05


def rate(samples):
    """Bytes/s over (time, bytes so far) samples taken once a second."""
    if len(samples) < 2:
        return 0
    (t0, b0), (t1, b1) = samples[0], samples[-1]
    return int((b1 - b0) / (t1 - t0)) if t1 > t0 else 0


class Pace:
    def __init__(self, t):
        self.t = t
        self.made = {}  # recent pieces -> when the source made them (PIECE stamps)
        self.piece_secs = None  # real seconds per piece, once measured

    @property
    def declared(self):
        return getattr(self.t, "declared_pace", self.t.content_len / self.t.bitrate)

    def secs(self):
        """Seconds per piece: measured, else the declared one (never below MIN_PIECE_SECS)."""
        return max(MIN_PIECE_SECS, self.piece_secs or self.declared)

    def reset(self):
        """Starting over elsewhere (Swarm.start_over): the stamps of the pieces
        left behind say nothing about the new ones. The pace measured so far
        stays the best guess until the new pieces measure it again."""
        self.made.clear()

    def note(self, idx, ts):
        """Note when the source made a piece (only pieces we asked for and whose
        signature checked out: anything else could be made up); True the first
        time this measures the pace."""
        # kept for a pace_window, and as long as a stall may go on (its cause
        # looks at the stamps of the pieces around it); by the stamps themselves,
        # so a piece out of order can't keep old ones forever
        keep = max(PACE_WINDOW, cfg.stream.dead_after)
        # the stamp isn't covered by the piece's signature: one from the future
        # (beyond what clocks may differ by) is made up, and would push out every
        # real one. One from the past just ages out with the rest
        if idx in self.made or not math.isfinite(ts) or ts > time.time() + keep:
            return False
        self.made[idx] = ts
        newest = max(self.made.values())
        for i in [i for i, t in self.made.items() if newest - t > keep]:
            del self.made[i]
        # all along, not once: time over pieces made in the last pace_window of the
        # source's clock. A burst (a source catching up, or pieces fetched at once
        # with nearly equal stamps) and the pause before it average out, and only
        # a span of a few seconds of the stream is trusted
        last = max(self.made)
        t1 = self.made[last]
        recent = [i for i, t in self.made.items() if t1 - t <= PACE_WINDOW]
        first = min(recent)
        if last > first and t1 - self.made[first] >= PACE_SPAN:
            measured = self.piece_secs is None
            self.piece_secs = (t1 - self.made[first]) / (last - first)
            return measured
        return False

    def gap(self, first, last):
        """Longest time, by the source's own clock, between making two pieces in
        first..last (the ones we know of), or None: if the source paused, it
        shows here; if not, the pieces were made on time and reached us late."""
        # iterate self.made directly: first..last comes from peers' HAVEs and
        # could span a huge gap
        times = [t for i, t in sorted(self.made.items()) if first <= i <= last]
        if len(times) < 2:
            return None
        return max(b - a for a, b in itertools.pairwise(times))
