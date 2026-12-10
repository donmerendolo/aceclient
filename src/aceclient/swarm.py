"""Downloading one live stream: the parts (connections, pieces, stalls, uploads)
put together, and what goes out in order."""

import asyncio
import collections
import enum
import hashlib
import logging
import math
import socket
import time

from cryptography.hazmat.primitives.asymmetric import ed25519
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from .bencode import bencode
from .config import ago, cfg
from .connections import Connections
from .listen import listener, swarms
from .pace import Pace
from .peer import Peer
from .schedule import Pieces
from .stall import Stalls
from .transport import ENGINE_CODE
from .upload import Uploads, rate

log = logging.getLogger("ace")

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
# seconds a repeat's rest may take to be announced: emitters seen announce all
# of it within a fraction of one
REPEAT_WAIT = 2.0


class ChannelDead(Exception):
    pass


class Phase(enum.Enum):
    """Where the playback of a channel is (its value is what /status shows).

    STARTING   no piece numbering chosen yet: no peer has told us its pieces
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


class Swarm:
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
        self.opened_at = time.monotonic()
        self.video_at = None  # when the first piece went out
        self.skip_to = None  # where to go on once the piece going out is out
        self.jumped = False  # pieces were skipped: the output is told before the next
        self.skip_wait = None  # (where, until when): a repeat's rest not out yet
        self.peers = Connections(
            transport,
            peers,
            lambda addr, incoming: Peer(self, addr, incoming),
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
        self.start_live = True  # the start was placed by peers at the live edge
        self.made_out = None  # when the source made the last piece that went out
        self.stats_at, self.stats_from = self.opened_at, (None, 0)  # (edge, written)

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
        return raw.replace(bencode(placeholder), bencode(signature))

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

    def got_piece(self, idx, piece, ts):
        """A piece we asked for came in whole and signed: kept to upload, and its
        stamp (when the source made it) measures the pace."""
        if self.recorder:
            self.recorder.piece(idx, ts, piece)
        self.upload.keep(idx, piece, ts)
        if self.pace.note(idx, ts):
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
                "real pace %.2f s/piece (declared %.2f): starting at piece %d, "
                "%.0fs behind, instead of %d",
                self.pace.piece_secs,
                self.t.content_len / self.t.bitrate,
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
            p.lagging = behind > cfg.peers.lagging_back
            return p.lagging
        if behind <= cfg.peers.lagging:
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

    def numberings(self, peers):
        """Peers that have pieces, grouped by piece numbering. Unmeasured: no
        channel with two has been seen (an official emitter goes on from its
        last piece when it restarts), so this guards against what may not
        happen."""
        groups = []
        span = self.numbering_span()
        for p in sorted((p for p in peers if p.have), key=lambda p: max(p.have)):
            if groups and max(p.have) - max(groups[-1][-1].have) <= span:
                groups[-1].append(p)
            else:
                groups.append([p])
        return groups

    def numbering_span(self):
        """peers.numbering_span seconds, in pieces at the measured pace."""
        return math.ceil(cfg.peers.numbering_span / self.pace.secs())

    def live(self, group):
        """Whether some peer in the group is at the live edge (not in time shift)."""
        return any(not self.lagging(p) for p in group)

    def ours(self, group):
        span = self.numbering_span()
        return self.pieces.next is not None and any(
            abs(max(p.have) - self.pieces.next) <= span for p in group
        )

    def pick_numbering(self, groups, now):
        """Stay with the numbering we are playing unless it stalled (or holds only
        peers in time shift while a live one is there); else the one whose peers
        are giving the most (unchoked, data received, size). Never, once playing,
        one with only peers in time shift: that is old video. None: no choice."""
        mine = [g for g in groups if self.ours(g)]
        others_live = any(self.live(g) for g in groups if g not in mine)
        if (
            mine
            and now - self.progress_at <= cfg.stream.stall_resync
            and (self.live(mine[0]) or not others_live)
        ):
            return mine[0]
        choices = [g for g in groups if self.live(g)]
        if not choices:
            if self.phase in (Phase.PLAYING, Phase.STALLED):
                return mine[0] if mine else None
            choices = groups  # starting: read them, but held back (see not_live)
        return max(
            choices,
            key=lambda g: (
                sum(not p.choked for p in g),
                sum(p.got_bytes for p in g),
                len(g),
            ),
        )

    def edge(self, peers):
        """The newest piece there is. The emitter's, when it is one of them:
        nobody has a piece before it does, so a claim beyond its own is made up
        (with one or two peers, the middle claim below is no check at all).
        Else the highest claim that isn't wildly beyond what most peers report,
        leaving out peers in time shift (they are still downloaded from)."""
        if emitters := [p for p in peers if p.is_emitter]:
            return max(max(p.have) for p in emitters)
        tops = sorted(
            max(p.have) for p in [p for p in peers if not self.lagging(p)] or peers
        )
        outlier = math.ceil(cfg.peers.edge_outlier / self.pace.secs())
        return max(t for t in tops if t <= tops[len(tops) // 2] + outlier)

    def skip_repeat(self, secs):
        """The output starts leaving out a repeat of `secs` seconds, in the piece
        going out. Emitters re-send a stretch in one go and then go on where they
        were (every repeat recorded, all from one channel; one that doesn't is
        told by the timeline's "overshot"), so the stream should go on about `secs` of stream further: that
        many pieces at the bytes per second the stream has had (one fewer, in
        case it is a little before). Once the repeat is out up to there (it comes
        in one go, announced within a fraction of a second; what goes on comes
        with the emitter's next burst, seconds later), the pieces in between are
        skipped, never downloaded: the player gets the stream going on, not the
        repeat nor the wait to download it. Whether it will be left out: unless
        the stream's rate isn't known yet, it is, and if the rest of it isn't out
        within REPEAT_WAIT, it is downloaded after all (see schedule)."""
        rate = self.out.stream_rate() if hasattr(self.out, "stream_rate") else None
        if not rate or self.pieces.next is None or self.newest is None:
            return False
        land = self.pieces.next + round(secs * rate / self.t.content_len) - 1
        if land > self.newest + 1:  # the rest of the burst not announced yet
            self.skip_wait = (land, time.monotonic() + REPEAT_WAIT)
        elif land > self.pieces.next + 1:
            self.skip_to = land
        return True

    def start_over(self):
        """Forget the pieces asked for and got, and the start: chosen again."""
        for p in self.connected.values():
            for i in list(p.pending):
                p.forget(i)
        self.pieces.chunks.clear()
        self.pieces.done.clear()
        self.upload.drop()
        self.pace.reset()
        self.pieces.next = None
        self.jumped = self.written > 0  # the new start won't follow what went out

    def not_live(self, peers):
        """Why the piece about to go out is not live video, or None: only peers in
        time shift had it (while starting: once playing, they can't hold us up
        anyway), or the source made it more than stream.max_age ago."""
        made = self.pace.made.get(self.pieces.next)
        age = time.time() - made if made is not None else None
        old = cfg.stream.max_age and age is not None and age > cfg.stream.max_age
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

    def schedule(self):
        now = time.monotonic()
        groups = self.numberings(p for p in self.connected.values() if p.writer)
        if not groups:
            return
        peers = self.pick_numbering(groups, now)
        if peers is None:  # only old video around: nothing to do but wait
            return
        if self.pieces.next is not None and not self.ours(peers):
            log.warning(
                "switching to the peers numbering pieces around %d (%d peers; ours "
                "stalled or only in time shift)",
                max(max(p.have) for p in peers),
                len(peers),
            )
            self.start_over()  # chosen again right below, in the new numbering
        elif self.phase is Phase.BUFFERING and not self.start_live and self.live(peers):
            log.warning(
                "%s: a peer with the live stream: starting again from the live edge",
                self.t.content_id[:8],
            )
            self.start_over()
        newest = self.edge(peers)
        secs = self.pace.secs()  # measured pace, else the declared one
        behind = int(cfg.stream.start_behind / secs)
        if self.pieces.next is None:
            self.pieces.next = max(newest - behind, min(min(p.have) for p in peers))
            self.start_piece = self.pieces.next
            self.start_live = self.live(peers)
            self.progress_at = now
            log.info("starting at piece %d (newest %d)", self.pieces.next, newest)
            if self.phase is Phase.STARTING:
                self.enter(Phase.BUFFERING)
        # flush in-order pieces; the very first ones wait (3 s at most) until the
        # real pace is known, in case the start has to move further back
        if self.newest is None or newest > self.newest:
            if self.newest is not None:
                self.stalls.edge_gaps.append(now - self.edge_moved_at)
                if now - self.edge_moved_at > 3 * secs:
                    self.edge_resumed_at = now  # it had stood still: see resync
            self.edge_moved_at = now
        self.newest = newest
        if self.skip_wait is not None:
            land, until = self.skip_wait
            if newest >= land - 1:
                self.skip_wait = None
                if land > self.pieces.next:
                    log.info(
                        "%s: skipping pieces %d-%d, the rest of the emitter's repeat",
                        self.t.content_id[:8],
                        self.pieces.next,
                        land - 1,
                    )
                    self.pieces.next = land
            elif now > until:
                self.skip_wait = None
                log.info(
                    "%s: the rest of the emitter's repeat isn't out: downloading it",
                    self.t.content_id[:8],
                )
        pacing = (
            self.phase is Phase.BUFFERING
            and self.pace.piece_secs is None
            and now - self.opened_at < cfg.stream.pace_wait
        )
        while self.pieces.next in self.pieces.done and not pacing:
            if why := self.not_live(peers):
                self.hold(why)
                break
            self.hold(None)
            self.made_out = self.pace.made.get(self.pieces.next)
            self.stalls.emitted(now, newest)  # ends a stall: back to PLAYING
            if self.phase is Phase.BUFFERING:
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
                self.pieces.next, self.skip_to = self.skip_to, None
            self.stall_since, self.progress_at = None, now
        self.stalls.watch(peers, newest, now, secs)
        if newest > self.pieces.next:
            # skip a piece nobody can give us
            # only unchoked peers can actually send us a piece
            def available(i):
                return any(not p.choked and i in p.have for p in peers)

            if not available(self.pieces.next):
                self.stall_since = self.stall_since or now
                later = [
                    i
                    for i in range(self.pieces.next + 1, newest + 1)
                    if i in self.pieces.done or available(i)
                ]
                if later and now - self.stall_since > cfg.stream.stall_skip:
                    log.warning(
                        "piece %d unavailable, skipping to %d",
                        self.pieces.next,
                        later[0],
                    )
                    self.jumped = True
                    self.pieces.next, self.stall_since, self.progress_at = (
                        later[0],
                        None,
                        now,
                    )
            # peers claim to have it but nothing arrives: jump ahead to near the live edge
            else:
                self.stall_since = None
                # counted from when the live edge last resumed: after the emitter
                # stood still, what it sends when it resumes is worth waiting for
                waited = now - max(self.progress_at, self.edge_resumed_at)
                if waited <= cfg.stream.stall_resync:
                    return self.pieces.request_missing(peers, newest, now)
                target = max(self.pieces.next + 1, newest - behind)
                log.warning(
                    "stalled %.0fs on piece %d, resyncing at %d",
                    waited,
                    self.pieces.next,
                    target,
                )
                self.pieces.next, self.progress_at = target, now
                self.jumped = True
        self.pieces.request_missing(peers, newest, now)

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
            if now - self.stats_at >= cfg.log.status_every:
                self.stats(now)
                self.log_peers(now, logging.DEBUG)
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
            behind = (self.newest + 1 - self.pieces.next) * self.t.content_len / rate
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
            made = self.pace.made.get(self.pieces.next)
        stall = self.stalls.current
        behind = None
        if self.newest is not None and self.pieces.next is not None:
            behind = (self.newest + 1 - self.pieces.next) * secs
        up = [p for p in self.connected.values() if p.since is not None]
        # a stable order (the emitter, then as they connected): rows don't swap
        # places as their figures change
        up.sort(key=lambda p: (not p.is_emitter, p.since))
        return {
            "state": self.phase.value,
            "behind_live": behind,
            "pace": self.pace.piece_secs,
            "declared_pace": self.t.content_len / self.t.bitrate,
            "down": rate(self.rates),
            "up": self.upload.rate(),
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
                    "addr": f"{p.addr[0]}:{p.addr[1]}",
                    "emitter": p.is_emitter,
                    "incoming": p.incoming,
                    "choked": p.choked,
                    "lagging": p.lagging,
                    "rate": p.rate(now),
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
        return (
            f"{ip}:{port} ({'the emitter, ' if p.is_emitter else ''}"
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
            self.peers.rounds >= cfg.trackers.no_peers_rounds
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
