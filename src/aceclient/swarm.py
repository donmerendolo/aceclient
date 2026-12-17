"""Downloading one live stream: the parts (connections, pieces, stalls, uploads)
put together, and what goes out in order."""

import asyncio
import collections
import dataclasses
import enum
import hashlib
import logging
import math
import socket
import time

from cryptography.hazmat.primitives.asymmetric import ed25519
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from . import collect
from .bencode import bencode
from .config import ago, cfg
from .connections import Connections
from .listen import listener, swarms
from .net import hostport
from .pace import Pace, rate
from .peer import Peer
from .schedule import Pieces
from .stall import Stalls, resync_after
from .transport import ENGINE_CODE
from .ts import TICKS, ahead, piece_duration
from .upload import Uploads

log = logging.getLogger("ace")

# seconds a peer's newest piece may be behind the newest one it says exists;
# further, it is watching in time shift: still downloaded from, but not used to
# tell where the live edge is; and counted again once back under LAGGING_BACK
LAGGING = 60.0
LAGGING_BACK = 45.0
EDGE_OUTLIER = 30.0  # ignore HAVE claims this many seconds beyond most peers'
PACE_WAIT = 3.0  # seconds the first video may wait for the pace to be measured
STALL_SKIP = 6.0  # a piece nobody has is skipped after this long
STATUS_EVERY = 30.0  # seconds between a channel's status lines (info)
NO_PEERS_ROUNDS = 1  # tracker rounds after which, with no peer ever, give up

# startup buffer calibration (percentage of stream.start_behind: 4/5..6/5 gives
# 24..36 s for the default 30 s cushion, 8..12 s for 10 s)
START_MIN_RATIO = 4 / 5
START_MAX_RATIO = 6 / 5
# retarget immediately if the live-edge probe differs from the estimate by >1.8x
PROBE_RETARGET_RATIO = 1.8
# 2-piece DTS span rate must fall within this band of the endpoint piece
# durations; otherwise an internal cut or repeat sits between them
SPAN_MIN_RATIO = 0.65
SPAN_MAX_RATIO = 1.55
MIN_VIDEO_FRAMES = 5  # ignore tiny pre-cut / padded pieces when measuring pace
MIN_VIDEO_SECS = 0.25
MAX_START_HOPS = 2  # corrective jumps at startup before emitting anyway


def _valid_video(info):
    return (
        info is not None and info[3] >= MIN_VIDEO_FRAMES and info[0] >= MIN_VIDEO_SECS
    )


def _estimate_buffer(a, info_a, b, info_b, newest):
    """Estimate (secs_per_piece, buffer_secs_to_newest, used_span) from
    candidate start piece `a` and live-edge probe `b`."""
    dur_a, f0_a, _, _, jmp_a = info_a
    dur_b, f0_b, _, _, jmp_b = info_b
    span = b - a
    avg_dur = (dur_a + dur_b) / 2
    if span >= 2 and jmp_a == 0 and jmp_b == 0:
        dt_span = ahead(f0_b, f0_a) / TICKS
        span_rate = dt_span / span
        lo = min(dur_a, dur_b) * SPAN_MIN_RATIO
        hi = max(dur_a, dur_b) * SPAN_MAX_RATIO
        if lo <= span_rate <= hi:
            # pieces a .. newest - 1 inclusive match `start = newest - behind`
            tail = max(0, newest - 1 - b)
            return span_rate, dt_span + dur_b + tail * span_rate, True
    return avg_dur, avg_dur * max(1, newest - a), False


# MYINFO keys, named after the official engine's getters for them (see docs/protocolo.md)
MYINFO_KEYS = dict(
    zip(
        "abcdefghijklmnopqrst",
        [
            "is_accessible",
            "down_rate",
            "up_rate",
            "top_up_rate",
            "top_session_up_rate",
            "upload_rating",
            "position",
            "live_window_size",
            "min_piece",
            "max_piece",
            "distance_from_source",
            "ping_from_source",
            "time_from_source",
            "peer_type",
            "dedicated_download_rate",
            "channel_download_rate",
            "q",
            "lsp",
            "download_window_end",
            "mam",
        ],
        strict=True,
    )
)
# the stats the official engine puts in its handshake (EXTEND "mi")
HANDSHAKE_STATS = {
    "distance_from_source",
    "down_rate",
    "download_window_end",
    "is_accessible",
    "live_window_size",
    "lsp",
    "mam",
    "max_piece",
    "min_piece",
    "peer_type",
    "ping_from_source",
    "position",
    "time_from_source",
    "top_session_up_rate",
    "top_up_rate",
    "up_rate",
    "upload_rating",
}
STARTUP = 5.0  # seconds the official client says f=1 (starting up) in MYINFO


class ChannelDead(Exception):
    pass


class Phase(enum.Enum):
    """Where the playback of a channel is (its value is what /status shows).

    STARTING   no start piece chosen yet: no peer has told us its pieces
    BUFFERING  a start piece chosen; nothing gone out yet (the first pieces may
               wait for the real pace, and the start move back with it)
    PLAYING    pieces go out in order
    STALLED    the output paused longer than the channel's usual gaps (Stalls)

    A channel that dies or closes just stops in whatever phase it was."""

    STARTING = "starting"
    BUFFERING = "buffering"
    PLAYING = "playing"
    STALLED = "stalled"


# the only moves between phases (Swarm.enter refuses any other)
MOVES = {
    (Phase.STARTING, Phase.BUFFERING),  # peers told us their pieces: start chosen
    (Phase.BUFFERING, Phase.PLAYING),  # the first piece went out
    (Phase.PLAYING, Phase.STALLED),  # the output paused too long
    (Phase.STALLED, Phase.PLAYING),  # a piece went out again
}


@dataclasses.dataclass
class Startup:
    """State during Phase.BUFFERING (before the first piece goes out):
    calibrating the start piece with signed MPEG-TS DTS and waiting for pace."""

    started_at: float  # monotonic time BUFFERING began (PACE_WAIT counts from here)
    live: bool  # True if peers at the live edge placed the start
    probe: int | None = None  # live-edge piece requested alongside next
    dts_info: dict = dataclasses.field(default_factory=dict)  # idx -> piece_duration()
    hops: int = 0  # corrective start moves so far
    ready: bool = False  # True once startup calibration finished (or wasn't needed)


@dataclasses.dataclass
class RepeatLanding:
    """Searching for the piece where a skipped repeat actually ended."""

    low: int  # first piece skipped (floor: never go earlier or prune p.have)
    at: int  # piece currently landed on, waiting to be checked by Timeline.landing
    high: int | None = None  # first piece known to be past the repeat's end
    tries: int = 0  # corrective moves made so far


class Swarm:
    peer_class = Peer  # a probe's peers are another (probe.py)

    def __init__(self, transport, peers, out):
        self.t, self.out = transport, out
        self.recorder = None  # the channel's recording, if any (record.py)
        self.node_key = (
            ed25519.Ed25519PrivateKey.generate()
        )  # our node_id, signs EXTEND
        self.rates = collections.deque(maxlen=6)  # (time, received) once a second
        self.top_rate = 0
        self.start_piece = None
        self.pace = Pace(transport)
        self.startup: Startup | None = None
        self._pace_reported = False
        self.opened_at = time.monotonic()
        self.video_at = None  # when the first piece went out
        self.skip_to = None  # where to go on once the piece going out is out
        self.landing: RepeatLanding | None = None
        self.jumped = False  # pieces were skipped: the output is told before the next
        self.peers = Connections(
            transport,
            peers,
            lambda addr, incoming: self.peer_class(self, addr, incoming),
            lambda: self.upload.rechoke(),
        )
        self.connected = self.peers.connected  # the same dict, for every part
        self.upload = Uploads(transport, self.connected, self.pace.secs)
        self.pieces = Pieces(
            transport, self.connected, self.pace.secs, self.got_piece, self.peers.ban
        )
        self.phase = Phase.STARTING
        self.stalls = Stalls(
            transport,
            self.pace,
            self.pieces,
            self.connected,
            self.peers.reconnect,
            self.opened_at,
            lambda stalled: self.enter(Phase.STALLED if stalled else Phase.PLAYING),
        )
        self.stall_since, self.progress_at = None, 0.0
        self.newest = None  # live edge seen by the last schedule()
        self.edge_moved_at = self.edge_resumed_at = 0.0  # it moved / after standing
        self.written = 0  # bytes of video written out
        self.held = None  # why the video is held back (not live), or None
        self.made_out = None  # when the source made the last piece that went out
        # when the source made each piece got and not yet out: pace.made keeps
        # only the last minute of the source's clock, so with a source that makes
        # a piece now and then, an old piece's stamp would be gone before max_age
        # looked at it, and hours-old video went out
        self.made = {}
        self.stats_at, self.stats_from = self.opened_at, (None, 0)  # (edge, written)
        self._schedule_handle = None

    def need_schedule(self):
        """Coalesce schedule() calls triggered by a burst of wire messages."""
        if self._schedule_handle is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self.schedule()
            return
        self._schedule_handle = loop.call_soon(self._run_scheduled)

    def _run_scheduled(self):
        self._schedule_handle = None
        try:
            self.schedule()
        except Exception:
            log.exception("scheduler error")

    def handshake(self, peer_ip):
        """Extended handshake, as the official engine (3.2.11) sends it as a downloader.

        It must carry an ed25519 node_id and a signature over sha256 of the bencoded
        dict (made with a zero placeholder in its place)."""
        placeholder = bytes(64)
        d = {
            "ace_metadata_version": 1,
            "lsp": self.own_stats()["lsp"],
            "m": {"ut_metadata": 2},
            "mi": {k: v for k, v in self.own_stats().items() if k in HANDSHAKE_STATS}
            | {"live_window_size": 823, "upload_rating": 0},  # as the engine sends
            "node_id": self.node_key.public_key().public_bytes(
                Encoding.Raw, PublicFormat.Raw
            ),
            "nt": 1,
            "p": self.peers.port,
            "platform": 2,
            "pv": 2,
            "signature": placeholder,
            "stream_statuses": {},
            "ts": int(time.monotonic() - self.opened_at),
            "tt": "bt",
            "v": ENGINE_CODE,
        }
        for family in (socket.AF_INET, socket.AF_INET6):
            try:
                d["yourip"] = socket.inet_pton(family, peer_ip)  # how we see them
                break
            except OSError:
                pass
        raw = bencode(d)
        signature = self.node_key.sign(hashlib.sha256(raw).digest())
        return raw.replace(bencode(placeholder), bencode(signature), 1)

    def own_stats(self):
        """What we tell peers about ourselves: in the handshake (EXTEND "mi", by
        name) and every second in MYINFO (by letter, see MYINFO_KEYS). Names are
        the official engine's own; what each one does is in docs/protocolo.md."""
        last = self.pieces.next - 1 if self.pieces.next is not None else -1
        first = self.start_piece if self.start_piece is not None else -1
        newest = self.newest if self.newest is not None else last
        return {
            "is_accessible": int(listener.port is not None),
            "down_rate": rate(self.rates),
            "up_rate": self.upload.rate(),
            "top_up_rate": self.upload.top_rate,
            "top_session_up_rate": self.upload.top_rate,
            "upload_rating": int(time.monotonic() - self.opened_at < STARTUP),
            # peers only announce pieces within their live window (823 by default)
            # of our position. Sending the start piece, as the official client
            # seems to, made every peer go quiet once we had played that many
            # pieces: the channel stalled for good
            "position": self.pieces.next if self.pieces.next is not None else first,
            "live_window_size": max(0, min(823, last - first + 1)) if first >= 0 else 0,
            "min_piece": min(self.upload.store) if self.upload.store else first,
            "max_piece": max(self.upload.store) if self.upload.store else last,
            "distance_from_source": self.distance(),
            "ping_from_source": -1,
            "time_from_source": -1,
            "peer_type": 0,
            "dedicated_download_rate": 0,
            "channel_download_rate": 0,
            "q": 1,  # no getter reads it; the official client sends 1
            "lsp": newest,  # the source's newest piece we know of
            "download_window_end": (
                min(self.pieces.next + self.pieces.window() - 1, newest)
                if self.pieces.next is not None
                else last
            ),
            "mam": -1,  # manifest access mode (HLS)
        }

    def myinfo(self):
        """MYINFO (0x0b) payload, sent every second."""
        stats = self.own_stats()
        return bencode({letter: stats[name] for letter, name in MYINFO_KEYS.items()})

    def distance(self):
        """Our distance from the source (MYINFO k): 0 with the emitter among our
        peers, else one more than the closest peer that says its own."""
        peers = [p for p in self.connected.values() if p.since is not None]
        if any(p.is_emitter for p in peers):
            return 0
        known = [k for p in peers if isinstance(k := p.info.get(b"k"), int) and k >= 0]
        return min(known) + 1 if known else -1

    def enter(self, phase):
        """Move to another phase: only along MOVES, anything else is a bug."""
        if (self.phase, phase) not in MOVES:
            raise RuntimeError(f"no move from {self.phase.name} to {phase.name}")
        log.debug("%s: %s", self.t.content_id[:8], phase.value)
        self.phase = phase

    def on_wire(self, addr, way, data, kind=None):
        """Wire message hook (overridden by ProbeSwarm; forwards to Recorder)."""
        if self.recorder:
            self.recorder.wire(addr, way, data, kind=kind or "msg")

    def on_chunk(self, peer, idx, chunk, data, ts):
        """Chunk delivery hook (overridden by ProbeSwarm)."""
        return self.pieces.got_chunk(peer, idx, chunk, data, ts)

    def _report_first_pace(self):
        if not self._pace_reported and self.pace.piece_secs is not None:
            self._pace_reported = True
            collect.pace(self.t, self.pace.piece_secs, "first")

    def got_piece(self, idx, piece, ts):
        """A piece we asked for came in whole and signed: kept to upload, and its
        signed video DTS (and PIECE stamp) measure the pace."""
        if self.pieces.next is not None and idx < self.pieces.next:
            if self.recorder:  # asked for the recording only (see skip_to)
                self.recorder.piece(idx, ts, piece, skipped=True)
            return
        if self.recorder:
            self.recorder.piece(idx, ts, piece)
        if math.isfinite(ts):
            self.made[idx] = ts
        self.upload.keep(idx, piece, ts)
        info = piece_duration(piece[: self.t.content_len])
        if (st := self.startup) is not None and not st.ready:
            if info is not None:
                st.dts_info[idx] = info
            if self.pace.note(idx, ts) and st.probe is None:
                self._report_first_pace()
                self.restart_further_back()
            return
        if _valid_video(info) and self.pace.note_video(info[0]):
            self._report_first_pace()
        if self.pace.note(idx, ts):
            self._report_first_pace()
            self.restart_further_back()

    def restart_further_back(self):
        """The start was placed with the declared bitrate; with the real pace known,
        and before any video went out, move it back to a real start_behind."""
        if self.phase is not Phase.BUFFERING or self.newest is None:
            return
        want = int(cfg.stream.start_behind / self.pace.piece_secs)
        peers = [p for p in self.connected.values() if p.have and not p.choked]
        oldest = min((min(p.have) for p in peers), default=self.pieces.next)
        start = max(self.newest - want, oldest)
        if start < self.pieces.next:
            log.info(
                "%s: real pace %.2f s/piece (declared %.2f): starting at piece %d, "
                "%.0fs behind, instead of %d",
                self.t.content_id[:8],
                self.pace.piece_secs,
                self.pace.declared,
                start,
                (self.newest - start) * self.pace.piece_secs,
                self.pieces.next,
            )
            self.pieces.next = self.start_piece = start

    def lagging(self, p):
        """Far behind the live edge by its own account (watching in time shift):
        one that happened to answer first would otherwise set where we start
        (minutes or hours back), and the edge would then seem to stall."""
        lag = p.lag
        behind = lag * self.pace.secs() if lag is not None else 0.0
        # two thresholds, so a peer hovering around one doesn't flip in and out
        if p.lagging:
            p.lagging = behind > LAGGING_BACK
            return p.lagging
        if behind <= LAGGING:
            return False
        p.lagging = True
        if not p.said_lagging:
            p.said_lagging = True
            log.info(
                "peer %s:%d is %d pieces (%s%s) behind the newest one: not used "
                "to tell where the live edge is",
                *p.addr,
                lag,
                "" if self.pace.piece_secs else "about ",
                ago(lag * self.pace.secs())
                + ("" if self.pace.piece_secs else " at the declared pace"),
            )
        return True

    def live(self, peers):
        """Whether some of these peers are at the live edge (not in time shift)."""
        return any(not self.lagging(p) for p in peers)

    def edge(self, peers):
        """The newest piece there is. The emitter's, when it is one of them:
        nobody has a piece before it does, so a claim beyond its own is made up
        (with one or two peers, the middle claim below is no check at all).
        Because nt=2 is self-reported, when 3+ peers are present a claimed
        emitter wildly beyond the median is still rejected as an outlier, and
        multiple emitter claims take the lowest so a fake one can't pull ahead
        of the real one."""
        tops = sorted(
            max(p.have) for p in [p for p in peers if not self.lagging(p)] or peers
        )
        outlier = math.ceil(EDGE_OUTLIER / self.pace.secs())
        mid = tops[len(tops) // 2]
        if emitters := [p for p in peers if p.is_emitter]:
            em_tops = [max(p.have) for p in emitters]
            if len(tops) >= 3:
                em_tops = [t for t in em_tops if t <= mid + outlier]
            if em_tops:
                return min(em_tops)
        return max(t for t in tops if t <= mid + outlier)

    def skip_repeat(self, secs, ends):
        """The output starts leaving out a repeat of `secs` seconds, in the piece
        going out. Emitters re-send a stretch in one go, a byte copy, and then go
        on where they were (every repeat recorded), and the output knows where:
        `ends` bytes from the start of this piece (Timeline.ends). The piece
        holding that is where to go on: the pieces in between are skipped, never
        downloaded, and the player gets the stream going on, not the repeat nor
        the wait to download it. If that piece isn't out yet, it is waited for
        like any piece the emitter hasn't sent yet. Whether it will be left out:
        it is, once the swarm has started."""
        if self.pieces.next is None:
            return False
        land = self.pieces.next + max(0, ends) // self.t.content_len
        if land > self.pieces.next + 1:
            self.skip_to = land
        return True

    def landed(self):
        """The piece a repeat's skip landed on, before it goes out: whether the
        copy ends in it (see Timeline.landing). If its video is already past
        where the stream was cut, the copy ended in an earlier piece; if it is
        still well behind, in a later one. Either way it moves to the piece that
        should hold the end, by the seconds it is off over the seconds a piece
        holds, within what it has learnt: never before the first piece skipped,
        nor back to one known to be too far or forward to one known to be too
        early. Once an estimate has missed, never within a quarter of either
        end, so even bad estimates (pieces holding very different seconds of
        video) find it in a few steps, as a bisection would. True if it moved; that
        piece is checked the same way when it comes."""
        land, self.landing = self.landing, None
        check = getattr(self.out, "landing", None)
        verdict = check(self.pieces.done[land.at]) if check else None
        if verdict is None:
            return False
        low, at, high, tries = land.low, land.at, land.high, land.tries
        off, span = verdict
        pieces = round(abs(off) / span) if span > 0 else 1
        if off > 0:  # past the cut: back
            high, to = at, max(low, at - max(1, pieces))
        elif pieces > 1:  # the copy goes on for a while yet: forward
            low, to = at + 1, at + pieces
            to = min(to, high - 1) if high is not None else to
            to = min(to, max(at + 1, self.newest + 1))  # not past what exists
        else:  # the end is in this piece or the next: on, as it comes
            return False
        if tries and high is not None and high - low > 3:
            # an estimate already missed: never closer than a quarter to either
            # end, so a bad one still cuts the pieces left by a quarter at least
            quarter = (high - low) // 4
            to = min(max(to, low + quarter), high - 1 - quarter)
        if to == at or to < low or (high is not None and to >= high):
            return False
        log.info(
            "%s: piece %d is %.1fs %s where the emitter's repeat was cut: on to %d",
            self.t.content_id[:8],
            at,
            abs(off),
            "past" if off > 0 else "before",
            to,
        )
        if to > at and self.recorder:  # skipped too: for the recording only
            self.pieces.extra.update(range(max(at, to - self.pieces.window()), to))
        self.pieces.extra = {i for i in self.pieces.extra if not (to <= i < at)}
        self.landing, self.pieces.next = RepeatLanding(low, to, high, tries + 1), to
        return True

    def start_over(self):
        """Forget the pieces asked for and got, and the start: chosen again."""
        for p in self.connected.values():
            for i in list(p.pending):
                p.forget(i)
        self.pieces.chunks.clear()
        self.pieces.done.clear()
        self.made.clear()
        self.pieces.extra.clear()
        self.startup = None
        self.landing = self.skip_to = None
        self.upload.drop()
        self.pace.reset()
        self.pieces.next = None
        self.pieces.urgent = None
        self.jumped = self.written > 0  # the new start won't follow what went out

    def not_live(self, peers):
        """Why the piece about to go out is not live video, or None: only peers in
        time shift had it (while starting: once playing, they can't hold us up
        anyway), or the source made it more than stream.max_age ago.
        stream.max_age = 0 disables both checks."""
        if not cfg.stream.max_age:
            return None
        made = self.made.get(self.pieces.next)
        age = time.time() - made if made is not None else None
        old = age is not None and age > cfg.stream.max_age
        why = []
        if self.phase is Phase.BUFFERING and not self.live(peers):
            why.append(f"only peers in time shift ({len(peers)})")
        if why or old:
            if age is not None:
                why.append(f"video made {ago(age)} ago")
            return ", ".join(why)
        return None

    def hold(self, why):
        if why and not self.held:
            log.warning("%s: not playing: %s", self.t.content_id[:8], why)
        elif self.held and not why:
            log.warning("%s: live video: playing", self.t.content_id[:8])
        self.held = why

    def _pick_start(self, peers, newest, behind, secs, now):
        if self.pieces.next is None:
            self.pieces.next = max(newest - behind, min(min(p.have) for p in peers))
            self.start_piece = self.pieces.next
            ready = self.pace.piece_secs is not None or cfg.stream.start_behind <= 0
            probe = None
            if not ready:
                cand = (
                    newest - 1
                    if any(not p.choked and newest - 1 in p.have for p in peers)
                    else newest
                )
                probe = cand if cand > self.pieces.next else None
            self.startup = Startup(
                started_at=now,
                live=self.live(peers),
                probe=probe,
                ready=ready,
            )
            self.progress_at = now
            log.info(
                "%s: starting at piece %d (newest %d)",
                self.t.content_id[:8],
                self.pieces.next,
                newest,
            )
            if self.phase is Phase.STARTING:
                self.enter(Phase.BUFFERING)
        if self.newest is None or newest > self.newest:
            if self.newest is not None:
                self.stalls.edge_gaps.append(now - self.edge_moved_at)
                if now - self.edge_moved_at > 3 * secs:
                    self.edge_resumed_at = now  # it had stood still: see resync
            self.edge_moved_at = now
        self.newest = newest

    def _finish_start(self, rate=None):
        if self.startup is not None:
            self.startup.probe = None
            self.startup.dts_info.clear()
            self.startup.ready = True
        if rate is not None:
            self.pace.set_dts(rate)
            self._report_first_pace()

    def _move_start(self, new_next):
        old = self.pieces.next
        probe = self.startup.probe if self.startup is not None else None
        if old is not None and old != new_next and old != probe:
            for p in self.connected.values():
                if old in p.pending:
                    p.forget(old, cancel=True)
        self.pieces.next = self.start_piece = new_next

    def _place_start(self, peers, newest, now):
        """Calibrate the starting piece before emitting video, using signed
        MPEG-TS DTS durations of the candidate start piece and a live-edge probe."""
        st = self.startup
        if st is None or st.ready:
            return
        target = cfg.stream.start_behind
        a, b = self.pieces.next, st.probe
        if a is None:
            return
        if b is not None and b <= a:
            st.probe = b = None
        oldest = min(min(p.have) for p in peers)

        if now - st.started_at >= PACE_WAIT:
            info_a = st.dts_info.get(a)
            info_b = st.dts_info.get(b) if b is not None else None
            rate = (
                info_a[0]
                if _valid_video(info_a)
                else info_b[0]
                if _valid_video(info_b)
                else None
            )
            self._finish_start(rate)
            return

        a_done = a in self.pieces.done
        b_done = b is not None and b in self.pieces.done

        if b is not None and not b_done:
            # if the chosen probe isn't on any unchoked peer, switch to one that is
            unchoked = [p for p in peers if not p.choked]
            if unchoked and not any(b in p.have for p in unchoked):
                cand = (
                    newest - 1
                    if any(newest - 1 in p.have for p in unchoked)
                    else newest
                    if any(newest in p.have for p in unchoked)
                    else None
                )
                st.probe = b = cand if cand is not None and cand > a else None

        if b_done and not a_done:
            info_b = st.dts_info.get(b)
            if not _valid_video(info_b):
                # only step probe back when the piece did contain video frames
                # (tiny pre-cut piece); an audio-only piece (None) drops probe
                if (
                    info_b is not None
                    and b - 1 > a
                    and newest - (b - 1) <= 3
                    and any(not p.choked and b - 1 in p.have for p in peers)
                ):
                    st.probe = b - 1
                else:
                    st.probe = None
                return
            dur_b = info_b[0]
            est = self.pace.secs()
            has_a = any(not p.choked and a in p.have for p in peers)
            off = (
                dur_b / est > PROBE_RETARGET_RATIO
                or est / dur_b > PROBE_RETARGET_RATIO
                or not has_a
            )
            if off and st.hops < MAX_START_HOPS:
                new_next = max(newest - max(1, round(target / dur_b)), oldest)
                if new_next != a:
                    log.info(
                        "%s: probe piece %d is %.2fs of video (estimate %.2fs): "
                        "moving start %d -> %d",
                        self.t.content_id[:8],
                        b,
                        dur_b,
                        est,
                        a,
                        new_next,
                    )
                    self._move_start(new_next)
                    self.pace.set_dts(dur_b)
                    st.hops += 1
            return

        if not a_done or (b is not None and not b_done):
            return

        info_a = st.dts_info.get(a)
        info_b = st.dts_info.get(b) if b is not None else None
        va, vb = _valid_video(info_a), _valid_video(info_b)
        if not va and not vb:
            self._finish_start(None)
            return
        if va and vb and b is not None and b > a:
            rate, est_buf, _ = _estimate_buffer(a, info_a, b, info_b, newest)
        else:
            rate = info_a[0] if va else info_b[0]
            est_buf = rate * max(1, newest - a)

        lo, hi = target * START_MIN_RATIO, target * START_MAX_RATIO
        if (
            lo <= est_buf <= hi
            or abs(est_buf - target) <= rate / 2
            or st.hops >= MAX_START_HOPS
            or (est_buf < lo and a <= oldest)
        ):
            # avoid opening directly on a piece containing an internal timestamp
            # jump (e.g. the cut of an emitter repeat): step to the clean piece
            # right after it while hops remain
            if va and info_a[4] > 0 and st.hops < MAX_START_HOPS and a + 1 < newest:
                log.info(
                    "%s: start piece %d has an internal timestamp jump: "
                    "moving start %d -> %d",
                    self.t.content_id[:8],
                    a,
                    a,
                    a + 1,
                )
                self._move_start(a + 1)
                self.pace.set_dts(rate)
                st.hops += 1
                if a + 1 in self.pieces.done:
                    self._place_start(peers, newest, now)
                return
            if (
                st.hops
                or abs(rate - self.pace.declared) / max(self.pace.declared, 0.05) > 0.25
            ):
                log.info(
                    "%s: real pace %.2f s/piece (declared %.2f): starting at piece %d, "
                    "%.0fs behind",
                    self.t.content_id[:8],
                    rate,
                    self.pace.declared,
                    a,
                    est_buf,
                )
            self._finish_start(rate)
            return

        want = max(1, round(target / rate))
        new_next = max(newest - want, oldest)
        if new_next == a:
            self._finish_start(rate)
            return
        log.info(
            "%s: real pace %.2f s/piece (declared %.2f): moving start %d -> %d "
            "(%.0fs behind instead of %.0fs)",
            self.t.content_id[:8],
            rate,
            self.pace.declared,
            a,
            new_next,
            (newest - new_next) * rate,
            est_buf,
        )
        self._move_start(new_next)
        self.pace.set_dts(rate)
        st.hops += 1
        if new_next in self.pieces.done:
            self._place_start(peers, newest, now)

    def _emit_ready(self, peers, newest, now):
        # flush in-order pieces; the very first ones wait (PACE_WAIT at most from
        # when BUFFERING began) until startup calibration lands or pace is known
        if (
            (st := self.startup) is not None
            and (not st.ready or self.pace.piece_secs is None)
            and now - st.started_at < PACE_WAIT
        ):
            return
        while self.pieces.next in self.pieces.done:
            if (
                self.landing is not None
                and self.landing.at == self.pieces.next
                and self.landed()
            ):
                continue  # went back: that piece is the one wanted now
            if why := self.not_live(peers):
                self.hold(why)
                break
            self.hold(None)
            self.made_out = self.made.get(self.pieces.next)
            self.made = {i: t for i, t in self.made.items() if i > self.pieces.next}
            self.stalls.emitted(now, newest)  # ends a stall: back to PLAYING
            if self.phase is Phase.BUFFERING:
                self.startup = None
                self.video_at = time.monotonic()
                self.enter(Phase.PLAYING)
            data = self.pieces.done.pop(self.pieces.next)
            if self.jumped and hasattr(self.out, "jumped"):
                self.out.jumped()  # what follows starts mid-frame
            self.jumped = False
            self.out(data)
            self.written += len(data)
            self.pieces.next += 1
            if self.skip_to is not None:  # the rest of a repeat: not even asked for
                log.info(
                    "%s: skipping pieces %d-%d, the rest of the emitter's repeat",
                    self.t.content_id[:8],
                    self.pieces.next,
                    self.skip_to - 1,
                )
                self.landing = RepeatLanding(self.pieces.next, self.skip_to)
                if self.recorder:  # the repeat, for the recording: never goes out
                    lo = max(self.pieces.next, self.skip_to - self.pieces.window())
                    self.pieces.extra.update(range(lo, self.skip_to))
                self.pieces.next, self.skip_to = self.skip_to, None
            self.stall_since, self.progress_at = None, now

    def _recover_stall(self, peers, newest, behind, secs, now):
        # only unchoked peers can actually send us a piece
        if not any(not p.choked and self.pieces.next in p.have for p in peers):
            self.stall_since = self.stall_since or now
            nxt = self.pieces.next
            # search peers' sets and done directly: newest comes from peers
            # and could be wildly far ahead of next
            later = min(
                (
                    i
                    for s in (
                        self.pieces.done,
                        *(p.have for p in peers if not p.choked),
                    )
                    for i in s
                    if nxt < i <= newest
                ),
                default=None,
            )
            skip_after = min(
                max(STALL_SKIP, 1.5 * secs), max(STALL_SKIP, cfg.stream.dead_after / 2)
            )
            if later is not None and now - self.stall_since > skip_after:
                log.warning(
                    "%s: piece %d unavailable, skipping to %d",
                    self.t.content_id[:8],
                    self.pieces.next,
                    later,
                )
                self.jumped = True
                self.landing = None
                self.pieces.next, self.stall_since, self.progress_at = (
                    later,
                    None,
                    now,
                )
            return
        # peers claim to have it but nothing arrives: jump ahead to near the live edge
        self.stall_since = None
        # counted from when the live edge last resumed: after the emitter
        # stood still, what it sends when it resumes is worth waiting for
        waited = now - max(self.progress_at, self.edge_resumed_at)
        if waited <= resync_after(secs):
            return
        target = max(self.pieces.next + 1, newest - behind)
        log.warning(
            "%s: stalled %.0fs on piece %d, resyncing at %d",
            self.t.content_id[:8],
            waited,
            self.pieces.next,
            target,
        )
        self.landing = None
        self.pieces.next, self.progress_at = target, now
        self.jumped = True

    def schedule(self):
        now = time.monotonic()
        peers = [p for p in self.connected.values() if p.writer and p.have]
        if not peers:
            return
        if self.startup is not None and not self.startup.live and self.live(peers):
            log.warning(
                "%s: a peer with the live stream: starting again from the live edge",
                self.t.content_id[:8],
            )
            self.start_over()
        newest = self.edge(peers)
        secs = self.pace.secs()  # measured pace, else remembered, else declared
        behind = max(0, round(cfg.stream.start_behind / secs))
        self._pick_start(peers, newest, behind, secs, now)
        self._place_start(peers, newest, now)
        self._emit_ready(peers, newest, now)
        self.stalls.watch(peers, newest, now, secs)
        if newest > self.pieces.next:
            self._recover_stall(peers, newest, behind, secs, now)
        probe = self.startup.probe if self.startup is not None else None
        floor = self.landing.low if self.landing is not None else None
        self.pieces.request_missing(peers, newest, now, probe=probe, floor=floor)

    async def run(self):
        swarms[self.t.infohash] = self
        try:
            await self.loop()
        except asyncio.CancelledError:  # closed (no viewers): say how it was going
            now = time.monotonic()
            if self.stalls.current:
                log.warning(
                    "%s: closed while the video was stopped (%.0fs). Cause: %s",
                    self.t.content_id[:8],
                    now - self.stalls.current.since,
                    self.stalls.cause(now),
                )
            self.log_peers(now)
            raise
        finally:
            if self._schedule_handle is not None:
                self._schedule_handle.cancel()
                self._schedule_handle = None
            if self.pace.piece_secs:
                collect.pace(self.t, self.pace.piece_secs, "closed")
            self.pace.remember()
            self.peers.remember()
            if swarms.get(self.t.infohash) is self:
                del swarms[self.t.infohash]
            self.peers.close()

    async def loop(self):
        self.peers.spawn(self.peers.trackers())
        while True:
            now = time.monotonic()
            self.peers.dial(now)
            try:
                self.schedule()
            except Exception:
                log.exception("scheduler error")
            self.rates.append((now, self.pieces.received))
            self.top_rate = max(self.top_rate, rate(self.rates))
            self.upload.sample(now)
            self.upload.rechoke()
            if now - self.stats_at >= STATUS_EVERY:
                self.stats(now)
                self.log_peers(now, logging.DEBUG)
                self.pace.remember()
                self.peers.remember()
            if dead := self.dead(now):
                if self.stalls.current:
                    dead += f". Cause: {self.stalls.cause(now)}"
                self.log_peers(now)
                raise ChannelDead(dead)
            await asyncio.sleep(1)

    def stats(self, now):
        """Log how far behind the live edge we are and whether we keep up with it."""
        (edge0, written0), secs = self.stats_from, now - self.stats_at
        self.stats_at, self.stats_from = now, (self.newest, self.written)
        if self.newest is None or self.pieces.next is None:
            return
        out = (self.written - written0) / secs / 1e3
        live = ""
        if edge0 is not None and self.newest > edge0:
            rate = (self.newest - edge0) * self.t.content_len / secs
            ahead_of = self.newest + 1 - self.pieces.next  # < 0: waiting past it
            behind = max(0, ahead_of) * self.t.content_len / rate
            live = f", live {rate / 1e3:.0f} KB/s, {behind:.0f}s behind the live edge"
        stalls = ""
        if took := self.stalls.took:
            stalls = f", {len(took)} stalls ({sum(took):.0f}s)"
            self.stalls.took = []
        up = self.upload.rate()
        up = f", up {up / 1e3:.0f} KB/s to {self.upload.uploading()}" if up else ""
        log.info(
            "%s: out %.0f KB/s%s%s%s, %d peers (%d unchoked, %d incoming)",
            self.t.content_id[:8],
            out,
            live,
            up,
            stalls,
            sum(p.since is not None for p in self.connected.values()),
            sum(not p.choked for p in self.connected.values()),
            sum(p.incoming and p.since is not None for p in self.connected.values()),
        )

    def status(self, now):
        """Live figures for /status."""
        secs, wall = self.pace.secs(), time.time()
        made = self.made_out
        if made is None and self.pieces.next is not None:
            made = self.made.get(self.pieces.next)
        stall = self.stalls.current
        behind = None
        if self.newest is not None and self.pieces.next is not None:
            behind = (self.newest + 1 - self.pieces.next) * secs
        up = [p for p in self.connected.values() if p.since is not None]
        # most useful peers first (total bytes received), connection time as tiebreaker
        up.sort(key=lambda p: (-p.got_bytes, p.since))
        return {
            "state": self.phase.value,
            "behind_live": behind,
            "pace": self.pace.piece_secs,
            "declared_pace": self.pace.declared,
            "down": rate(self.rates),
            "up": self.upload.rate(),
            "got": self.pieces.received,  # bytes, since the channel opened
            "sent": self.upload.uploaded,
            "stall": stall
            and {"for": now - stall.since, "cause": self.stalls.cause(now)},
            "held": self.held,
            # how old the video is, by the source's clock: what went out last,
            # or, before anything did, the piece waiting to go (held back, maybe)
            "video_age": wall - made if made else None,
            "connecting": len(self.connected) - len(up),
            "known": len(self.peers.known),
            "peers": [
                {
                    "addr": hostport(p.addr),
                    "emitter": p.is_emitter,
                    "support": p.is_support,
                    "bootstrap": p.is_bootstrap,
                    "incoming": p.incoming,
                    "choked": p.choked,
                    "lagging": p.lagging,
                    "rate": p.recent_rate(now),
                    "up": rate(p.up_samples),
                    "got": p.got_bytes,
                    "sent": p.uploaded,
                    "pieces": len(p.have),
                    "pending": len(p.pending),
                    # how old what it sends is: the last piece's stamp
                    "age": wall - p.made_at if p.made_at else None,
                }
                for p in up
            ],
        }

    def describe_peer(self, addr, p, now):
        ip, port = addr[:2]
        if p.since is None:
            how = (
                f"TCP up {now - p.tcp_at:.0f}s, no handshake"
                if p.tcp_at
                else f"no TCP after {now - p.started:.0f}s"
            )
            return f"{ip}:{port} ({how})"
        span = f" {min(p.have)}-{max(p.have)}" if p.have else ""
        role = (
            "the emitter, "
            if p.is_emitter
            else "support, "
            if p.is_support
            else "bootstrap, "
            if p.is_bootstrap
            else ""
        )
        return (
            f"{ip}:{port} ({role}"
            f"{'incoming, ' if p.incoming else ''}"
            f"{'choked' if p.choked else 'unchoked'} for {now - p.since:.0f}s, "
            f"has {len(p.have)} pieces{span}, asked {p.asked_chunks} chunks, "
            f"got {p.got_chunks} ({p.got_bytes / 1e3:.0f} KB), "
            f"sent {p.uploaded / 1e3:.0f} KB, "
            f"{len(p.pending)} pieces pending)"
        )

    def log_peers(self, now, level=logging.INFO):
        """What every peer was doing: why a channel ended, or how it is going."""
        if not log.isEnabledFor(level):
            return
        for addr, p in self.connected.items():
            if p.since is not None:
                log.log(
                    level,
                    "%s: peer %s",
                    self.t.content_id[:8],
                    self.describe_peer(addr, p, now),
                )
        stuck = [
            self.describe_peer(a, p, now)
            for a, p in self.connected.items()
            if p.since is None
        ]
        if stuck:
            log.log(
                level,
                "%s: still connecting: %s",
                self.t.content_id[:8],
                ", ".join(stuck),
            )

    def dead(self, now):
        """Why the channel should be given up on, or None."""
        peers = self.connected.values()
        state = (
            f"{sum(p.since is not None for p in peers)} peers connected, "
            f"{sum(not p.choked for p in peers)} unchoked, "
            f"{sum(p.since is None for p in peers)} connecting, "
            f"{len(self.peers.known)} known"
        )
        deadline = cfg.stream.start_deadline
        started = self.phase in (Phase.PLAYING, Phase.STALLED)
        held = f": {self.held}" if self.held else ""
        if not started and now - self.opened_at > deadline:
            # peers but no video (choked, nothing to give, only old video): fail
            # fast so the viewer gets a 503 and can try another stream
            return f"no video within {deadline:.0f}s of opening{held} ({state})"
        if now - self.stalls.emitted_at > cfg.stream.dead_after:
            return f"no video for {cfg.stream.dead_after:.0f}s{held} ({state})"
        if (stale := getattr(self.out, "repeating_for", None)) and (
            secs := stale(now)
        ) > cfg.stream.dead_after:
            # the emitter loops over what it already sent: as dead as no video,
            # and Dispatcharr can only switch to another source if we hang up
            return f"the stream has only repeated itself for {secs:.0f}s ({state})"
        if (
            self.peers.rounds >= NO_PEERS_ROUNDS
            and listener.port is None  # else peers may still connect to us
            and not self.peers.answered
            and not self.connected
            and all(a in self.peers.failed for a in self.peers.known)
        ):
            # every announced peer was tried and none even answered the handshake:
            # only us (or stale/fake tracker entries) out there
            return (
                f"no reachable peer after {self.peers.rounds} tracker rounds "
                f"({len(self.peers.known)} announced, none answered)"
            )
        return None
