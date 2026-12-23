"""The emitter's real pace, from signed video timestamps and PIECE times.

The bitrate a channel declares can be way off (up to 14x). Signed MPEG-TS video
DTS durations measure seconds per piece from the video itself (immune to emitter
pauses and bursts), and remembered values in paces.json give a warm starting
estimate on reopen. PIECE timestamps are still kept for stall diagnosis (gap())
and as a fallback for streams without video DTS."""

import collections
import itertools
import json
import logging
import math
import threading
import time

from .config import cfg, state_path
from .writer import keep

log = logging.getLogger("ace")

PACE_SPAN = 2.0  # seconds of the source's piece times needed to measure its pace
# seconds of the source's own clock the pace is measured over (time between the
# pieces it makes: a burst and the pause before it even out)
PACE_WINDOW = 60.0
PACE_PIECES = 30  # rolling window of signed video piece durations
SPAN_SEED = 3  # weight of a validated 2-piece startup span in the rolling window
REMEMBER_PACES = 10_000  # channels paces.json keeps measured paces for
# floor on seconds/piece: prevents a crafted bitrate or timestamps from blowing
# up piece windows, upload stores, and viewer backlogs into millions of pieces
MIN_PIECE_SECS = 0.05
MAX_PIECE_SECS = 60.0  # ceiling for values loaded from paces.json

_known_paces = None  # infohash hex -> float seconds/piece, loaded on first use
_known_paces_lock = threading.Lock()


def known_paces():
    """Remembered video seconds/piece per channel (paces.json), used as the
    initial estimate before the first startup pieces confirm the real pace."""
    global _known_paces
    if _known_paces is not None:
        return _known_paces
    with _known_paces_lock:
        if _known_paces is None:
            loaded = {}
            if path := state_path("paces.json"):
                try:
                    with open(path, encoding="utf-8") as f:
                        data = json.load(f)
                    if not isinstance(data, dict):
                        raise TypeError("expected a JSON object")
                    loaded = data
                except FileNotFoundError:
                    pass
                except (OSError, ValueError, TypeError) as e:
                    log.warning("ignoring %s: %r", path, e)
            _known_paces = loaded
    return _known_paces


def rate(samples):
    """Bytes/s over (time, bytes so far) samples taken once a second."""
    if len(samples) < 2:
        return 0
    (t0, b0), (t1, b1) = samples[0], samples[-1]
    return int((b1 - b0) / (t1 - t0)) if t1 > t0 else 0


SMOOTH_TAU = 2.5  # seconds: light EMA over 1s rate samples for /status display


class Smooth:
    """Light time-aware exponential moving average for /status speeds."""

    def __init__(self, tau=SMOOTH_TAU):
        self.tau = tau
        self.value = None
        self.at = None

    def update(self, now, raw):
        if self.value is None or self.at is None:
            self.value = float(raw)
        else:
            dt = now - self.at
            if dt > 0:
                alpha = 1.0 - math.exp(-dt / self.tau)
                self.value += alpha * (raw - self.value)
        if raw == 0 and self.value < 500:  # < 0.5 KB/s: settle cleanly to 0
            self.value = 0.0
        self.at = now
        return round(self.value)

    def get(self, fallback=0):
        return round(self.value) if self.value is not None else fallback


class Pace:
    def __init__(self, t):
        self.t = t
        self.made = {}  # recent pieces -> when the source made them (PIECE stamps)
        self.dts_durs = collections.deque(maxlen=PACE_PIECES)
        self.dts_secs = None  # real seconds/piece from signed video DTS
        self.piece_secs = None  # real seconds per piece, once measured
        self._saved = None  # last value persisted to paces.json
        ih = getattr(t, "infohash", None)
        val = known_paces().get(ih.hex()) if isinstance(ih, bytes) else None
        self.remembered = (
            float(val)
            if isinstance(val, (int, float))
            and not isinstance(val, bool)
            and math.isfinite(val)
            and MIN_PIECE_SECS <= val <= MAX_PIECE_SECS
            else None
        )

    @property
    def declared(self):
        return getattr(self.t, "declared_pace", self.t.content_len / self.t.bitrate)

    def secs(self):
        """Seconds per piece: measured, else remembered, else declared."""
        return max(MIN_PIECE_SECS, self.piece_secs or self.remembered or self.declared)

    def reset(self):
        """Starting over elsewhere (Swarm.start_over): the stamps of the pieces
        left behind say nothing about the new ones. The pace measured so far
        stays the best guess until the new pieces measure it again."""
        self.made.clear()

    def set_dts(self, secs):
        """Set the measured pace from a validated startup DTS measurement; True
        the first time this measures the pace."""
        if not math.isfinite(secs) or secs < MIN_PIECE_SECS:
            return False
        measured = self.piece_secs is None
        self.dts_durs.clear()
        self.dts_durs.extend([secs] * SPAN_SEED)
        self.dts_secs = self.piece_secs = secs
        return measured

    def note_video(self, dur):
        """Note one verified piece's MPEG-TS video duration (seconds); True the
        first time this measures the pace."""
        if not math.isfinite(dur) or dur < MIN_PIECE_SECS:
            return False
        self.dts_durs.append(dur)
        measured = self.piece_secs is None
        self.dts_secs = sum(self.dts_durs) / len(self.dts_durs)
        self.piece_secs = self.dts_secs
        return measured

    def remember(self):
        """Persist the DTS-measured pace for this infohash in paces.json."""
        ih = getattr(self.t, "infohash", None)
        if not isinstance(ih, bytes) or self.dts_secs is None:
            return
        val = round(min(MAX_PIECE_SECS, max(MIN_PIECE_SECS, self.dts_secs)), 3)
        if (
            self._saved is not None
            and abs(val - self._saved) / max(self._saved, MIN_PIECE_SECS) < 0.02
        ):
            return
        key, paces = ih.hex(), known_paces()
        paces.pop(key, None)
        paces[key] = val  # last written goes last
        while len(paces) > REMEMBER_PACES:
            del paces[next(iter(paces))]
        self._saved = val
        if path := state_path("paces.json"):
            keep(path, json.dumps(paces).encode(), "channel paces")

    def note(self, idx, ts):
        """Note when the source made a piece (only pieces we asked for and whose
        signature checked out: anything else could be made up); True the first
        time this measures the pace."""
        # kept for a pace_window, and as long as a stall may go on (its cause
        # looks at the stamps of the pieces around it); by the stamps themselves,
        # so a piece out of order can't keep old ones forever
        keep_for = max(PACE_WINDOW, cfg.stream.dead_after)
        # the stamp isn't covered by the piece's signature: one from the future
        # (beyond what clocks may differ by) is made up, and would push out every
        # real one. One from the past just ages out with the rest
        if idx in self.made or not math.isfinite(ts) or ts > time.time() + keep_for:
            return False
        self.made[idx] = ts
        newest = max(self.made.values())
        for i in [i for i, t in self.made.items() if newest - t > keep_for]:
            del self.made[i]
        # signed video DTS takes precedence over PIECE.ts (which is distorted by
        # emitter pauses and bursts); PIECE.ts remains the fallback without video
        if self.dts_secs is not None:
            return False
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
