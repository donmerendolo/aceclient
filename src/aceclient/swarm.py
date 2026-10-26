"""Downloading one live stream: finding peers, scheduling pieces, writing them in order."""

import asyncio
import collections
import concurrent.futures
import dataclasses
import hashlib
import itertools
import json
import logging
import math
import random
import socket
import string
import struct
import time

from cryptography.hazmat.primitives.asymmetric import ed25519
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from .bencode import bencode
from .config import cfg, state_path, write_atomic
from .listen import listener, swarms
from .peer import HAVE, LOST, Duplicate, Peer
from .trackers import announce
from .transport import ENGINE_CODE

log = logging.getLogger("ace")

_announce_pool = None


def announce_pool():
    """Announces block a thread for up to 10 s on a dead tracker: their own pool,
    so a dozen dead ones can't hold up opening channels or serving playlists."""
    global _announce_pool
    if _announce_pool is None:
        _announce_pool = concurrent.futures.ThreadPoolExecutor(
            cfg.trackers.threads, "announce"
        )
    return _announce_pool


UPLOAD_CLOCK = [0.0]  # when the upload rate limit lets the next chunk go, all channels
# MYINFO keys, named after the official engine's getters for them (see the README)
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
    reconnected_edge: int | None = None  # live edge when we reconnected to peers
    reconnected_at: float = 0.0
    stale_jump: int = 0  # how far ahead the fresh connections put the edge at once
    emitter: bool = False  # the emitter itself was one of the peers
    told: int = 0  # newest piece peers said exists in their MYINFO stats
    told_edge: int = 0  # live edge from their HAVEs when they said so
    probed: set = dataclasses.field(default_factory=set)  # reconnected to first
    all_reconnected: bool = False  # the rest too, after the first came back ahead

    def __post_init__(self):
        self.top_edge, self.edge_moved_at = self.edge, self.since

    def update(self, peers, newest, piece, now):
        self.peers = max(self.peers, len(peers))
        self.emitter |= any(getattr(p, "is_emitter", False) for p in peers)
        told = [n for p in peers if (n := getattr(p, "newest_known", None))]
        if told and max(told) - newest > self.told - self.told_edge:
            self.told, self.told_edge = max(told), newest
        if newest > self.top_edge:
            self.top_edge, self.edge_moved_at = newest, now
        self.still = max(self.still, now - self.edge_moved_at)
        # fresh connections tell us right away (their first message lists their
        # pieces) what the stale ones didn't; a stopped emitter that resumes only
        # moves the edge later, and gradually or in a burst of its own
        if (
            self.reconnected_edge is not None
            and not self.stale_jump
            and now - self.reconnected_at <= cfg.stream.reconnect_window
            and newest > self.reconnected_edge + 2
        ):
            self.stale_jump = newest - self.reconnected_edge
        self.offered |= any(not p.choked and piece in p.have for p in peers)
        self.asked |= any(piece in p.pending for p in peers)

    def cause(self, received, secs, needed, piece_secs, made_gap=None):
        """Why the output stopped, in a few words. made_gap: the longest gap, by
        the source's clock, between making the pieces around the stall."""
        moved = self.top_edge - self.edge
        rate = (received - self.received) / secs / 1e3
        if not self.peers:
            return "no peers: every peer with pieces was gone"
        # MYINFO keeps coming every second: peers that say there are newer pieces
        # than they have told us about (HAVE) are lagging or stale, not the emitter
        if self.told - self.told_edge > 2:
            return (
                f"stale peer connections: the live edge stood still for "
                f"{self.still:.1f}s here, while the peers' own stats said piece "
                f"{self.told} existed, {self.told - self.told_edge} pieces further on"
            )
        if self.stale_jump:
            return (
                f"stale peer connections: the live edge stood still for "
                f"{self.still:.1f}s on the peers we had, and reconnecting found it "
                f"{self.stale_jump} pieces further on"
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


_good_peers = None  # infohash hex -> ["host:port", ...], loaded on first use


def good_peers():
    """Peers that gave us data, per channel: on reopening it we connect to them at
    once instead of waiting for the trackers and trying dead peers first."""
    global _good_peers
    if _good_peers is None:
        _good_peers = {}
        if path := state_path("peers.json"):
            try:
                with open(path, encoding="utf-8") as f:
                    _good_peers = json.load(f)
            except FileNotFoundError:
                pass
            except (OSError, ValueError) as e:
                log.warning("ignoring %s: %r", path, e)
    return _good_peers


def addr_of(text):
    host, _, port = text.rpartition(":")
    return host, int(port)


class Swarm:
    def __init__(self, transport, peers, out):
        self.t, self.out = transport, out
        # port we announce when not listening: fixed per stream so trackers keep one
        # entry for us instead of piling up a new one on every restart
        self.fixed_port = 20000 + int.from_bytes(transport.infohash[:2], "big") % 40000
        self.peer_id = (
            b"R30------"
            + "".join(
                random.choices(string.ascii_letters + string.digits, k=11)
            ).encode()
        )
        self.node_key = (
            ed25519.Ed25519PrivateKey.generate()
        )  # our node_id, signs EXTEND
        self.received = 0  # bytes of chunk data received
        self.rates = collections.deque(maxlen=6)  # (time, received) once a second
        self.top_rate = 0
        self.start_piece = None
        self.made = {}  # recent pieces -> when the source made them (PIECE stamps)
        self.piece_secs = None  # real seconds per piece, once measured
        self.ignored = set()  # addresses that turned out to be us
        self.tasks = set()
        self.fails = {}  # addr -> connection attempts in a row that got no answer
        self.store = {}  # piece -> (source time, piece with signature): to upload
        self.uploaded = 0  # bytes of chunks sent to peers
        self.turns = []  # peer addresses, in the order slots go round
        self.rechoked_at, self.turned_at = -1e9, time.monotonic()
        self.up_rates = collections.deque(maxlen=6)  # (time, uploaded) once a second
        self.top_up_rate = 0
        self.rejoin = {}  # addr -> until when to retry it often (we hung up on it)
        remembered = good_peers().get(transport.infohash.hex(), [])
        self.known, self.connected, self.failed = (
            set(peers) | {addr_of(a) for a in remembered if isinstance(a, str)},
            {},
            {},
        )  # failed: addr -> time
        self.chunks, self.done = {}, {}  # idx -> {chunk: data}, idx -> content
        self.next = None  # next piece to write out
        self.stall_since, self.progress_at = None, 0.0
        self.emitted_at = self.opened_at = (
            time.monotonic()
        )  # last video written / start
        self.emitted_any = False
        self.stall = None  # Stall while the output is stopped
        self.stalls = []  # durations of the stalls since the last status line
        self.edge_at_emit, self.received_at_emit = None, 0
        self.rounds = 0  # completed tracker rounds
        self.trackers_ok = 0  # trackers that answered in the last round
        self.answered = set()  # peers that ever completed a handshake (real ones)
        self.newest = None  # live edge seen by the last schedule()
        self.edge_moved_at = self.edge_resumed_at = 0.0  # it moved / after standing
        self.edge_gaps = collections.deque(maxlen=60)  # seconds between edge moves
        self.written = 0  # bytes of video written out
        self.stats_at, self.stats_from = self.opened_at, (None, 0)  # (edge, written)

    @property
    def port(self):
        """Port we announce: the forwarded one while we accept incoming peers."""
        return listener.port or self.fixed_port

    def is_us(self, addr):
        # trackers hand us back our own entry: our public IP with the port we announce
        return (
            addr in self.ignored or addr[1] == self.fixed_port or listener.is_us(addr)
        )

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
            "p": self.port,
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

    def rate(self, samples=None):
        """Download (or other) rate over the last few seconds, bytes/s."""
        samples = self.rates if samples is None else samples
        if len(samples) < 2:
            return 0
        (t0, b0), (t1, b1) = samples[0], samples[-1]
        return int((b1 - b0) / (t1 - t0)) if t1 > t0 else 0

    def own_stats(self):
        """What we tell peers about ourselves: in the handshake (EXTEND "mi", by
        name) and every second in MYINFO (by letter, see MYINFO_KEYS). Names are
        the official engine's own; what each one does is in the README."""
        last = self.next - 1 if self.next is not None else -1
        first = self.start_piece if self.start_piece is not None else -1
        newest = self.newest if self.newest is not None else last
        return {
            "is_accessible": int(listener.port is not None),
            "down_rate": self.rate(),
            "up_rate": self.rate(self.up_rates),
            "top_up_rate": self.top_up_rate,
            "top_session_up_rate": self.top_up_rate,
            "upload_rating": int(time.monotonic() - self.opened_at < STARTUP),
            # peers only announce pieces within their live window (823 by default)
            # of our position. Sending the start piece, as the official client
            # seems to, made every peer go quiet once we had played that many
            # pieces: the channel stalled for good
            "position": self.next if self.next is not None else first,
            "live_window_size": max(0, min(823, last - first + 1)) if first >= 0 else 0,
            "min_piece": min(self.store) if self.store else first,
            "max_piece": max(self.store) if self.store else last,
            "distance_from_source": self.distance(),
            "ping_from_source": -1,
            "time_from_source": -1,
            "peer_type": 0,
            "dedicated_download_rate": 0,
            "channel_download_rate": 0,
            "q": 1,  # no getter reads it; the official client sends 1
            "lsp": newest,  # the source's newest piece we know of
            "download_window_end": (
                min(self.next + cfg.peers.window - 1, newest)
                if self.next is not None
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

    def piece_time(self, idx, ts):
        """Note when the source created a piece (Unix time in every PIECE message):
        the declared bitrate can be way off, these give the real pace."""
        if idx in self.made:
            return
        self.made[idx] = ts
        if len(self.made) > 4 * cfg.stream.output_backlog:
            del self.made[min(self.made)]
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
            if measured:
                self.restart_further_back()

    def restart_further_back(self):
        """The start was placed with the declared bitrate; with the real pace known,
        and before any video went out, move it back to a real start_behind."""
        if self.emitted_any or self.next is None or self.newest is None:
            return
        want = int(cfg.stream.start_behind / self.piece_secs)
        peers = [p for p in self.connected.values() if p.have and not p.choked]
        oldest = min((min(p.have) for p in peers), default=self.next)
        start = max(self.newest - want, oldest)
        if start < self.next:
            log.info(
                "real pace %.2f s/piece (declared %.2f): starting at piece %d, "
                "%.0fs behind, instead of %d",
                self.piece_secs,
                self.t.content_len / self.t.bitrate,
                start,
                (self.newest - start) * self.piece_secs,
                self.next,
            )
            self.next = self.start_piece = start

    def got_chunk(self, peer, idx, chunk, data, ts=0.0):
        """Store a requested chunk; returns True when it completed a piece."""
        size = min(self.t.chunk_len, self.t.piece_len - chunk * self.t.chunk_len)
        if (
            idx not in peer.pending
            or not 0 <= chunk < self.t.n_chunks
            or len(data) != size
        ):
            return False
        self.received += len(data)
        peer.got_chunks += 1
        peer.got_bytes += len(data)
        peer.deliveries.append((time.monotonic(), len(data)))
        parts = self.chunks.setdefault(idx, {})
        parts[chunk] = data
        if len(parts) < self.t.n_chunks:
            return False
        piece = b"".join(parts[c] for c in range(self.t.n_chunks))
        del self.chunks[idx]
        peer.forget(idx)
        peer.slow = 0
        for p in self.connected.values():
            if idx in p.pending:  # it was asked as well, and the other won
                p.forget(idx, cancel=True)
                self.too_slow(p)
        if self.t.verify(piece):
            self.done[idx] = piece[: self.t.content_len]
            self.keep(idx, piece, ts)
        else:
            log.warning("bad signature on piece %d from %s:%d", idx, *peer.addr)
            peer.have.discard(idx)
        return True

    # --- uploading: the recent pieces we hold, as the peers we got them from had them
    # (content + signature, and the time the source made them)

    def keep(self, idx, piece, ts):
        if not cfg.upload.enabled or idx in self.store:
            return
        self.store[idx] = (ts, piece)
        self.tell(HAVE, idx)
        while len(self.store) > max(cfg.upload.pieces, 0):
            old = min(self.store)
            del self.store[old]
            self.tell(LOST, old)

    def remember_peers(self):
        """Keep the peers we connected to that sent us data, the best first."""
        best = sorted(
            (p for p in self.connected.values() if not p.incoming and p.got_bytes),
            key=lambda p: -p.got_bytes,
        )
        if not best:
            return
        key, peers = self.t.infohash.hex(), good_peers()
        new = [f"{p.addr[0]}:{p.addr[1]}" for p in best]
        old = [a for a in peers.pop(key, []) if a not in new]
        peers[key] = (new + old)[: cfg.peers.remember]  # last written goes last
        while len(peers) > cfg.peers.remember_channels:
            del peers[next(iter(peers))]
        if path := state_path("peers.json"):
            try:
                write_atomic(path, json.dumps(peers).encode())
            except OSError as e:
                log.warning("can't keep good peers in %s: %r", path, e)

    def drop_store(self):
        for idx in list(self.store):
            self.tell(LOST, idx)
        self.store.clear()

    def tell(self, kind, idx):
        for p in self.connected.values():
            if p.since is not None and p.writer:
                p.send(kind, struct.pack(">Q", idx))

    def bitfield(self):
        """BITFIELD payload for the pieces we hold, or None."""
        if not self.store:
            return None
        first, last = min(self.store), max(self.store)
        bits = bytearray((last - first + 8) // 8)
        for i in self.store:
            bits[(i - first) >> 3] |= 0x80 >> ((i - first) & 7)
        return struct.pack(">QI", first, last - first + 1) + bytes(bits)

    def chunk(self, idx, chunk):
        """(source time, data) of a chunk we can serve, or None."""
        found = self.store.get(idx)
        if found is None or not 0 <= chunk < self.t.n_chunks:
            return None
        ts, piece = found
        return ts, piece[chunk * self.t.chunk_len : (chunk + 1) * self.t.chunk_len]

    def rechoke(self):
        """Who may download from us (upload.slots of the interested peers), as the
        official engine (BitTornado's choker) does: the ones sending us the most
        right now, all slots but one; that one, and any left over, to the rest in
        turn (optimistic unchoke), so a newcomer gets to show whether it gives
        back. Reconsidered every upload.rechoke_every seconds; in between, only a
        free slot is filled, so slots don't hop around and requests aren't lost."""
        now = time.monotonic()
        up = cfg.upload
        peers = [p for p in self.connected.values() if p.since is not None]
        slots = up.slots if up.enabled else 0
        for p in peers:
            if not p.am_choking and not p.wants:
                p.choke(True)
        # the turn order: newcomers at a random place, as BitTornado
        known = set(self.turns)
        for p in peers:
            if p.addr not in known:
                self.turns.insert(random.randint(0, len(self.turns)), p.addr)
        here = {p.addr: p for p in peers}
        self.turns = [a for a in self.turns if a in here]
        open_ = [p for p in peers if not p.am_choking]
        if now - self.rechoked_at < up.rechoke_every and len(open_) <= slots:
            for a in self.turns:  # only fill free slots
                p = here[a]
                if len(open_) >= slots:
                    break
                if p.wants and p.am_choking:
                    p.choke(False)
                    open_.append(p)
            return
        self.rechoked_at = now
        if now - self.turned_at >= up.optimistic_every:
            self.turned_at = now
            # the next one waiting goes first: its turn
            for k, a in enumerate(self.turns[1:], 1):
                if here[a].wants and here[a].am_choking:
                    self.turns = self.turns[k:] + self.turns[:k]
                    break
        wanting = [p for p in peers if p.wants]
        feeding = [p for p in wanting if (p.rate(now) or 0) >= up.min_rate * 1000]
        feeding.sort(key=lambda p: -(p.rate(now) or 0))
        chosen = feeding[: max(0, slots - 1)]
        for a in self.turns:
            if len(chosen) >= slots:
                break
            if here[a].wants and here[a] not in chosen:
                chosen.append(here[a])
        for p in peers:
            if p.wants:
                p.choke(p not in chosen)

    def uploading(self):
        return sum(not p.am_choking for p in self.connected.values())

    async def throttle(self, n):
        """Wait so that uploads of all channels stay within upload.max_rate."""
        rate = cfg.upload.max_rate * 1000
        if rate <= 0:
            return
        now = time.monotonic()
        start = max(UPLOAD_CLOCK[0], now)
        UPLOAD_CLOCK[0] = start + n / rate
        if start > now:
            await asyncio.sleep(start - now)

    def lagging(self, p):
        """Far behind the live edge by its own account (watching in time shift):
        one that happened to answer first would otherwise set where we start
        (minutes or hours back), and the edge would then seem to stall."""
        lag = p.lag
        behind = lag * self.secs() if lag is not None else 0.0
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
                "peer %s:%d is %d pieces (%.0fs) behind the newest one: not used "
                "to tell where the live edge is",
                *p.addr,
                lag,
                lag * self.secs(),
            )
        return True

    def numberings(self, peers):
        """Peers that have pieces, grouped by piece numbering."""
        groups = []
        for p in sorted((p for p in peers if p.have), key=lambda p: max(p.have)):
            if (
                groups
                and max(p.have) - max(groups[-1][-1].have) <= cfg.peers.numbering_gap
            ):
                groups[-1].append(p)
            else:
                groups.append([p])
        return groups

    def ours(self, group):
        return self.next is not None and any(
            abs(max(p.have) - self.next) <= cfg.peers.numbering_gap for p in group
        )

    def pick_numbering(self, groups, now):
        """Stay with the numbering we are playing unless it stalled; else the one
        whose peers are giving the most (unchoked, data received, size)."""
        mine = [g for g in groups if self.ours(g)]
        if mine and now - self.progress_at <= cfg.stream.stall_resync:
            return mine[0]
        return max(
            groups,
            key=lambda g: (
                any(not self.lagging(p) for p in g),  # not only time-shifted ones
                sum(not p.choked for p in g),
                sum(p.got_bytes for p in g),
                len(g),
            ),
        )

    def schedule(self):
        now = time.monotonic()
        groups = self.numberings(p for p in self.connected.values() if p.writer)
        if not groups:
            return
        peers = self.pick_numbering(groups, now)
        if self.next is not None and not self.ours(peers):
            log.warning(
                "switching to the peers numbering pieces around %d (%d peers; ours stalled)",
                max(max(p.have) for p in peers),
                len(peers),
            )
            for p in self.connected.values():
                for i in list(p.pending):
                    p.forget(i)
            self.chunks.clear()
            self.done.clear()
            self.drop_store()
            self.next = None
        # live edge: highest claim that isn't wildly beyond what most peers report,
        # leaving out peers in time shift (they are still downloaded from)
        tops = sorted(
            max(p.have) for p in [p for p in peers if not self.lagging(p)] or peers
        )
        newest = max(t for t in tops if t <= tops[len(tops) // 2] + cfg.peers.outlier)
        secs = self.secs()  # measured pace, else the declared one
        behind = int(cfg.stream.start_behind / secs)
        if self.next is None:
            self.next = max(newest - behind, min(min(p.have) for p in peers))
            self.start_piece = self.next
            self.progress_at = now
            log.info("starting at piece %d (newest %d)", self.next, newest)
        # flush in-order pieces; the very first ones wait (3 s at most) until the
        # real pace is known, in case the start has to move further back
        if self.newest is None or newest > self.newest:
            if self.newest is not None:
                self.edge_gaps.append(now - self.edge_moved_at)
                if now - self.edge_moved_at > 3 * secs:
                    self.edge_resumed_at = now  # it had stood still: see resync
            self.edge_moved_at = now
        self.newest = newest
        pacing = (
            not self.emitted_any
            and self.piece_secs is None
            and now - self.opened_at < cfg.stream.pace_wait
        )
        while self.next in self.done and not pacing:
            if self.stall:
                self.end_stall(now)
            data = self.done.pop(self.next)
            self.out(data)
            self.written += len(data)
            self.next += 1
            self.stall_since, self.progress_at = None, now
            self.emitted_at, self.emitted_any = now, True
            self.edge_at_emit, self.received_at_emit = newest, self.received
        self.watch_stall(peers, newest, now, secs)
        if newest > self.next:
            # skip a piece nobody can give us
            # only unchoked peers can actually send us a piece
            def available(i):
                return any(not p.choked and i in p.have for p in peers)

            if not available(self.next):
                self.stall_since = self.stall_since or now
                later = [
                    i
                    for i in range(self.next + 1, newest + 1)
                    if i in self.done or available(i)
                ]
                if later and now - self.stall_since > cfg.stream.stall_skip:
                    log.warning(
                        "piece %d unavailable, skipping to %d", self.next, later[0]
                    )
                    self.next, self.stall_since, self.progress_at = later[0], None, now
            # peers claim to have it but nothing arrives: jump ahead to near the live edge
            else:
                self.stall_since = None
                # counted from when the live edge last resumed: after the emitter
                # stood still, what it sends when it resumes is worth waiting for
                waited = now - max(self.progress_at, self.edge_resumed_at)
                if waited <= cfg.stream.stall_resync:
                    return self.request_missing(peers, newest, now)
                target = max(self.next + 1, newest - behind)
                log.warning(
                    "stalled %.0fs on piece %d, resyncing at %d",
                    waited,
                    self.next,
                    target,
                )
                self.next, self.progress_at = target, now
        self.request_missing(peers, newest, now)

    def watch_stall(self, peers, newest, now, secs):
        if not self.emitted_any:
            return
        if self.stall is None and now - self.emitted_at > self.stall_threshold(secs):
            self.stall = Stall(
                self.emitted_at, self.next, self.edge_at_emit, self.received_at_emit
            )
        s = self.stall
        if not s:
            return
        s.update([p for p in peers if p.have], newest, self.next, now)
        # the edge stuck on every peer can be the emitter, or connections that went
        # stale: peers that stop telling us about new pieces, while a fresh
        # connection to the same peer gets them. Reconnect once to find out.
        # Not all at once: a few first (those we get most from), and the rest only
        # if those come back further on; if they don't, it is the emitter, and
        # the others are better kept.
        if s.reconnected_edge is None and s.still >= cfg.stream.stall_resync:
            up = self.reconnectable()
            probe = up[: max(1, cfg.stream.reconnect_probe)]
            s.reconnected_edge, s.reconnected_at = s.top_edge, now
            s.probed = {p.addr for p in probe}
            if probe:
                log.info(
                    "%s: live edge stuck for %.0fs on all %d peers: reconnecting to %d",
                    self.t.content_id[:8],
                    s.still,
                    len(up),
                    len(probe),
                )
                self.reconnect(probe, now)
        elif s.stale_jump and not s.all_reconnected:
            rest = [p for p in self.reconnectable() if p.addr not in s.probed]
            s.all_reconnected = True
            if rest:
                log.info(
                    "%s: reconnecting found the edge %d pieces further on: "
                    "reconnecting to the other %d peers too",
                    self.t.content_id[:8],
                    s.stale_jump,
                    len(rest),
                )
                self.reconnect(rest, now)

    def reconnectable(self):
        """Connected peers we may hang up on to reconnect, those we get most from
        first. Never the emitter: nobody has a piece before it does, so its HAVEs
        are the real live edge even while it sends us nothing, and a busy source
        may not take us back."""
        up = [
            p
            for p in self.connected.values()
            if p.since is not None and not p.is_emitter
        ]
        return sorted(up, key=lambda p: p.got_bytes, reverse=True)

    def reconnect(self, peers, now):
        for p in peers:
            p.kick()
            self.rejoin[p.addr] = now + cfg.stream.dead_after

    def stall_threshold(self, secs):
        """How long the output may pause before it counts as a stall: some
        emitters deliver in bursts every few seconds, which viewers' buffers
        absorb; only pauses well beyond the channel's usual gaps are reported."""
        usual = 0.0
        if len(self.edge_gaps) >= 20:  # enough that one long freeze doesn't count
            usual = sorted(self.edge_gaps)[int(len(self.edge_gaps) * 0.9)]
        # but a pause longer than the cushion viewers start with always counts
        return min(
            max(cfg.stream.stall_min, 3 * secs, 1.5 * usual),
            max(cfg.stream.stall_min, cfg.stream.start_behind),
        )

    def secs(self):
        return self.piece_secs or self.t.content_len / self.t.bitrate

    def stall_cause(self, now):
        s, secs = self.stall, self.secs()
        return s.cause(
            self.received,
            now - s.since,
            self.t.content_len / secs / 1e3,
            secs,
            self.made_gap(s.edge, max(s.piece, s.top_edge)),
        )

    def made_gap(self, first, last):
        """Longest time, by the source's own clock, between making two pieces in
        first..last (the ones we know of), or None: if the source paused, it
        shows here; if not, the pieces were made on time and reached us late."""
        times = [self.made[i] for i in range(first, last + 1) if i in self.made]
        if len(times) < 2:
            return None
        return max(b - a for a, b in itertools.pairwise(times))

    def end_stall(self, now):
        took = now - self.stall.since
        why, piece, self.stall = self.stall_cause(now), self.stall.piece, None
        self.stalls.append(took)
        jumped = f", went on at piece {self.next}" if self.next != piece else ""
        log.warning(
            "%s: video stopped %.1fs at piece %d%s. Cause: %s",
            self.t.content_id[:8],
            took,
            piece,
            jumped,
            why,
        )

    def request_missing(self, peers, newest, now):
        for d in (self.chunks, self.done):
            for i in [i for i in d if i < self.next]:
                del d[i]
        for p in peers:
            for i, t0 in list(p.pending.items()):
                if i < self.next:
                    p.forget(i, cancel=True)
                elif now - t0 > cfg.peers.request_timeout:
                    p.forget(i, cancel=True)
                    self.too_slow(p)
            for i in [i for i in p.have if i < self.next - 64]:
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
                return cfg.peers.min_pieces
            return max(cfg.peers.min_pieces, math.ceil(r * cfg.peers.backlog / piece))

        def eta(p):  # seconds until it would have delivered one more piece
            return (len(p.pending) + 1) * piece / speed(p)

        def can_give(p, i):
            return not p.choked and i in p.have

        # chunk requests out per peer: `backlog` seconds of its speed, as the
        # official engine (2 + 4 s worth); unmeasured ones start at the minimum
        for p in peers:
            r = rates[p] or 0.0
            p.inflight_cap = cfg.peers.min_inflight + math.ceil(
                r * cfg.peers.backlog / self.t.chunk_len
            )
            p.pump()

        # the piece due next, late on its peer: ask another one too (priority,
        # past the limits); whichever delivers later is cancelled. If that one is
        # late too, a third, and so on: one more each time the last one asked
        # falls behind, so a peer that never delivers can't hold the stream up.
        i = self.next
        holders = [p for p in peers if i in p.pending]
        if i not in self.done and holders:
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
                waited = now - holder.pending[i]
                usual = self.urgent_after(holder, i)
                if waited > cfg.peers.urgent_min and (
                    there > cfg.peers.urgent_factor * elsewhere or waited > usual
                ):
                    log.debug(
                        "%s: piece %d late on %s:%d, asking %s:%d too",
                        self.t.content_id[:8],
                        i,
                        *holder.addr,
                        *best.addr,
                    )
                    best.request(i, missing, first=True)
        busy = {i for p in peers for i in p.pending}
        for i in range(self.next, min(self.next + cfg.peers.window, newest + 1)):
            if i in self.done or i in busy:
                continue
            cands = [p for p in peers if can_give(p, i) and len(p.pending) < limit(p)]
            if cands:
                min(cands, key=lambda p: (eta(p), len(p.pending))).request(i)

    def urgent_after(self, p, i):
        """How long piece i may take on peer p, by p's own standard, before it is
        asked of another too: urgent_factor times what p takes for it (its speed,
        and the pieces asked of it before). Unmeasured: a piece's duration."""
        r = p.rate(time.monotonic())
        if r:
            ahead = sum(1 for j, t in p.pending.items() if t < p.pending[i]) + 1
            usual = ahead * self.t.piece_len / r
        else:
            usual = self.secs()
        return max(cfg.peers.urgent_min, cfg.peers.urgent_factor * usual)

    def too_slow(self, p):
        """A piece timed out on it, or another peer delivered it first."""
        p.slow += 1
        kick = cfg.peers.kick_slow
        if not kick or p.slow < kick or p.is_emitter or not p.writer:
            return
        others = [
            q for q in self.connected.values() if q is not p and q.have and not q.choked
        ]
        if others:
            log.info(
                "%s: hanging up on %s:%d, too slow %d times in a row",
                self.t.content_id[:8],
                *p.addr,
                p.slow,
            )
            p.writer.close()

    def accept(self, reader, writer, hs):
        """Take an incoming connection; False if we don't want it."""
        addr = writer.get_extra_info("peername")[:2]
        established = sum(p.since is not None for p in self.connected.values())
        if addr in self.connected or established >= cfg.peers.max_peers:
            return False
        task = asyncio.create_task(self.connect(addr, (reader, writer, hs)))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return True

    async def connect(self, addr, incoming=None):
        peer = self.connected[addr] = Peer(self, addr, incoming is not None)
        try:
            await peer.run(incoming)
        except Duplicate as e:
            log.debug("peer %s:%d: %s", *addr, e)
            if e.args[0] == "that's us":
                self.ignored.add(addr)
                self.known.discard(addr)
            self.failed[addr] = time.monotonic()
        except Exception as e:  # noqa: BLE001 - a bad peer must never take the client down
            if peer.kicked:
                log.debug("peer %s:%d: reconnecting", *addr)
                self.failed.pop(addr, None)
                return  # no failure on record: the loop reconnects right away
            if peer.since is None:
                # never got to talk (timeout, refused, reset, no handshake): most
                # peers a tracker lists are like this, so it's routine, not news
                log.debug("peer %s:%d: %r", *addr, e)
            else:  # it did talk: say what it sent before leaving
                msgs = ", ".join(f"{k:#04x}x{n}" for k, n in sorted(peer.seen.items()))
                log.info(
                    "peer %s:%d: %r after %.0fs connected; choked=%s pieces=%d "
                    "msgs=[%s]%s",
                    *addr,
                    e,
                    time.monotonic() - peer.since,
                    peer.choked,
                    len(peer.have),
                    msgs,
                    f" close={peer.closed_with!r}" if peer.closed_with else "",
                )
            self.failed[addr] = time.monotonic()
        finally:
            del self.connected[addr]
            self.rechoke()  # its slot, if it had one, goes to someone else
            if peer.since is not None:
                self.answered.add(addr)
                self.fails.pop(addr, None)
            elif incoming is None:
                self.fails[addr] = self.fails.get(addr, 0) + 1

    def retry_wait(self, addr):
        """Peers that never answer are retried less and less often; peers we just
        hung up on to reconnect are retried every few seconds for a while."""
        if time.monotonic() < self.rejoin.get(addr, 0):
            return cfg.peers.rejoin_every
        n = self.fails.get(addr, 1)
        return min(cfg.peers.retry_after * 2 ** (n - 1), cfg.peers.max_retry_wait)

    async def announce(self, url):
        """Peers from one tracker, or None if it failed."""
        try:
            peers = await asyncio.get_running_loop().run_in_executor(
                announce_pool(), announce, url, self.t.infohash, self.peer_id, self.port
            )
        except Exception as e:  # noqa: BLE001 - a dead tracker is not fatal
            log.debug("%s: %r", url, e)
            return None
        log.debug("%s: %d peers", url, len(peers))
        peers = [a for a in peers if not self.is_us(a)]
        self.known.update(peers)
        return peers

    async def trackers(self):
        while True:
            urls = dict.fromkeys(self.t.trackers + cfg.trackers.extra)
            # all trackers at once: a dead one delays nobody
            before = len(self.known)
            got = await asyncio.gather(*(self.announce(u) for u in urls))
            ok = [g for g in got if g is not None]
            new = len(self.known) - before
            news = new or self.rounds == 0 or len(ok) != self.trackers_ok
            self.trackers_ok = len(ok)
            log.log(
                logging.INFO if news else logging.DEBUG,
                "%s: trackers: %d of %d answered, %d peers listed (%d new)",
                self.t.content_id[:8],
                len(ok),
                len(got),
                len({a for g in ok for a in g}),
                new,
            )
            self.rounds += 1
            await asyncio.sleep(
                cfg.trackers.interval if self.connected else cfg.trackers.retry_interval
            )

    async def run(self):
        swarms[self.t.infohash] = self
        try:
            await self.loop()
        except asyncio.CancelledError:  # closed (no viewers): say how it was going
            now = time.monotonic()
            if self.stall:
                log.warning(
                    "%s: closed while the video was stopped (%.0fs). Cause: %s",
                    self.t.content_id[:8],
                    now - self.stall.since,
                    self.stall_cause(now),
                )
            self.log_peers(now)
            raise
        finally:
            self.remember_peers()
            if swarms.get(self.t.infohash) is self:
                del swarms[self.t.infohash]
            for t in self.tasks:
                t.cancel()

    async def loop(self):
        tasks = self.tasks
        tasks.add(asyncio.create_task(self.trackers()))
        while True:
            now = time.monotonic()
            idle = [
                a
                for a in self.known - set(self.connected)
                if now - self.failed.get(a, -1e9) > self.retry_wait(a)
            ]
            established = sum(p.since is not None for p in self.connected.values())
            slots = min(
                cfg.peers.max_peers - established,
                cfg.peers.max_connecting - (len(self.connected) - established),
            )
            for addr in idle[: max(0, slots)]:
                task = asyncio.create_task(self.connect(addr))
                tasks.add(task)
                task.add_done_callback(tasks.discard)
            try:
                self.schedule()
            except Exception:
                log.exception("scheduler error")
            self.rates.append((now, self.received))
            self.top_rate = max(self.top_rate, self.rate())
            if self.store and not cfg.upload.enabled:  # turned off while running
                self.drop_store()
            self.up_rates.append((now, self.uploaded))
            self.top_up_rate = max(self.top_up_rate, self.rate(self.up_rates))
            self.rechoke()
            if now - self.stats_at >= cfg.log.status_every:
                self.stats(now)
                self.log_peers(now, logging.DEBUG)
                self.remember_peers()
            if dead := self.dead(now):
                if self.stall:
                    dead += f". Cause: {self.stall_cause(now)}"
                self.log_peers(now)
                raise ChannelDead(dead)
            await asyncio.sleep(1)

    def stats(self, now):
        """Log how far behind the live edge we are and whether we keep up with it."""
        (edge0, written0), secs = self.stats_from, now - self.stats_at
        self.stats_at, self.stats_from = now, (self.newest, self.written)
        if self.newest is None or self.next is None:
            return
        out = (self.written - written0) / secs / 1e3
        live = ""
        if edge0 is not None and self.newest > edge0:
            rate = (self.newest - edge0) * self.t.content_len / secs
            behind = (self.newest + 1 - self.next) * self.t.content_len / rate
            live = f", live {rate / 1e3:.0f} KB/s, {behind:.0f}s behind the live edge"
        stalls = ""
        if self.stalls:
            stalls = f", {len(self.stalls)} stalls ({sum(self.stalls):.0f}s)"
            self.stalls = []
        up = self.rate(self.up_rates)
        up = f", up {up / 1e3:.0f} KB/s to {self.uploading()}" if up else ""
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
            f"{len(self.known)} known"
        )
        deadline = cfg.stream.start_deadline
        if not self.emitted_any and now - self.opened_at > deadline:
            # peers but no video (choked, or nothing to give): fail fast so the
            # viewer gets a 503 and can try another stream
            return f"no video within {deadline:.0f}s of opening ({state})"
        if now - self.emitted_at > cfg.stream.dead_after:
            return f"no video for {cfg.stream.dead_after:.0f}s ({state})"
        if (stale := getattr(self.out, "repeating_for", None)) and (
            secs := stale(now)
        ) > cfg.stream.dead_after:
            # the emitter loops over what it already sent: as dead as no video,
            # and Dispatcharr can only switch to another source if we hang up
            return f"the stream has only repeated itself for {secs:.0f}s ({state})"
        if (
            self.rounds >= cfg.trackers.no_peers_rounds
            and listener.port is None  # else peers may still connect to us
            and not self.answered
            and not self.connected
            and all(a in self.failed for a in self.known)
        ):
            # every announced peer was tried and none even answered the handshake:
            # only us (or stale/fake tracker entries) out there
            return (
                f"no reachable peer after {self.rounds} tracker rounds "
                f"({len(self.known)} announced, none answered)"
            )
        return None
