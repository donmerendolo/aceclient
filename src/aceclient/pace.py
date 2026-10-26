"""The emitter's real pace, from the time it made each piece.

Every PIECE message carries the Unix time the source made that piece. The bitrate
a channel declares can be way off; these stamps give seconds per piece as it is,
and show whether a pause was the source's or ours."""

import itertools

from .config import cfg


class Pace:
    def __init__(self, t):
        self.t = t
        self.made = {}  # recent pieces -> when the source made them (PIECE stamps)
        self.piece_secs = None  # real seconds per piece, once measured

    def secs(self):
        """Seconds per piece: measured, else the declared one."""
        return self.piece_secs or self.t.content_len / self.t.bitrate

    def note(self, idx, ts):
        """Note when the source made a piece; True the first time this measures
        the pace."""
        if idx in self.made:
            return False
        self.made[idx] = ts
        # kept for a pace_window, and as long as a stall may go on (its cause
        # looks at the stamps of the pieces around it)
        keep = max(cfg.stream.pace_window, cfg.stream.dead_after)
        newest = self.made[max(self.made)]
        while newest - self.made[oldest := min(self.made)] > keep:
            del self.made[oldest]
        # all along, not once: time over pieces made in the last pace_window of the
        # source's clock. A burst (a source catching up, or pieces fetched at once
        # with nearly equal stamps) and the pause before it average out, and only
        # a span of a few seconds of the stream is trusted
        last = max(self.made)
        t1 = self.made[last]
        recent = [i for i, t in self.made.items() if t1 - t <= cfg.stream.pace_window]
        first = min(recent)
        if last > first and t1 - self.made[first] >= cfg.stream.pace_span:
            measured = self.piece_secs is None
            self.piece_secs = (t1 - self.made[first]) / (last - first)
            return measured
        return False

    def gap(self, first, last):
        """Longest time, by the source's own clock, between making two pieces in
        first..last (the ones we know of), or None: if the source paused, it
        shows here; if not, the pieces were made on time and reached us late."""
        times = [self.made[i] for i in range(first, last + 1) if i in self.made]
        if len(times) < 2:
            return None
        return max(b - a for a, b in itertools.pairwise(times))
