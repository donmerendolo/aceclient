"""Uploading: the recent pieces we hold, as the peers we got them from had them
(content + signature, and the time the source made them), and who gets them."""

import asyncio
import collections
import math
import random
import statistics
import struct
import time

from .config import cfg
from .pace import Smooth, rate
from .wire import HAVE, LOST, MAX_BITFIELD

# who gets the slots: when upload.slots == 0 (default, automatic), slot count
# adapts with AIMD (+1 when clear, floor(0.8 * S) on congestion) using rolling
# median chunk serve latency and whether queued peers receive less than
# BITRATE_MARGIN * stream bitrate (scale-invariant across bitrates and fair
# across multiple channels sharing one uplink). Optimistic slots scale with
# active slots when peers are waiting; idle unchoked peers yield priority.
# When upload.slots > 0, classic BitTornado method 1 is kept with that fixed count.
RECHOKE_EVERY = 10.0
OPTIMISTIC_EVERY = 30.0
MIN_RATE = 1.0  # KB/s a peer must send us to be preferred
MAX_UPLOAD_PIECES = 256  # upper bound on pieces kept in RAM to upload
INITIAL_AUTO_SLOTS = 4  # starting slots in automatic mode
MIN_AUTO_SLOTS = 1  # floor: even a slow uplink can serve one peer cleanly
SHRINK_FACTOR = 0.8  # multiplicative decrease on congestion (AIMD fairness)
SHRINK_COOLDOWN = 25.0  # seconds after a shrink before probing +1 again
BITRATE_MARGIN = 1.10  # headroom required when queued (C/S >= 1.10 * B for VBR)
CONGESTED_QUEUE = 4  # queued chunks on a peer indicating sustained backlog
CONGESTED_DT = 0.4  # rolling median serve latency (s) indicating backlog
HIGH_DT = 1.2  # rolling median serve latency (s) across active peers -> overload
CLEAR_DT = 0.35  # rolling median serve latency (s) below which we may probe +1
IDLE_UPLOADER = 15.0  # seconds without a request before an unchoked peer yields

UPLOAD_CLOCK = [0.0]  # when the upload rate limit lets the next chunk go, all channels


class Uploads:
    """connected: the swarm's peers (shared, by address); secs: seconds per piece,
    as best known."""

    def __init__(self, t, connected, secs, waiting=lambda: 0):
        # pieces the viewer furthest behind has still to be sent (Output.waiting)
        self.waiting = waiting
        self.t, self.connected, self.secs = t, connected, secs
        self.store = {}  # piece -> (source time, piece with signature): to upload
        self.uploaded = 0  # bytes of chunks sent to peers
        self.turns = []  # peer addresses, in the order slots go round
        self.rechoked_at, self.turned_at = -1e9, time.monotonic()
        self.rates = collections.deque(maxlen=6)  # (time, uploaded) once a second
        self.smooth = Smooth()
        self.top_rate = 0
        self.auto_slots = INITIAL_AUTO_SLOTS
        self.shrunk_at = -1e9  # last auto shrink: ignore older stale latency samples
        self.throttled_at = -1e9  # last time upload.max_rate actively delayed a chunk

    @property
    def serving(self):
        return cfg.upload.enabled and cfg.upload.keep > 0

    def sample(self, now):
        """Once a second: the upload rate, and the store if uploading was turned off."""
        if self.store and not self.serving:
            self.drop()
        self.rates.append((now, self.uploaded))
        up = rate(self.rates)
        if len(self.rates) >= 2:
            self.smooth.update(now, up)
        for p in self.connected.values():  # each peer's too, shown in /live
            if p.since is None:
                continue
            p.up_samples.append((now, p.uploaded))
            if (sm := getattr(p, "up_smooth", None)) is not None and len(
                p.up_samples
            ) >= 2:
                sm.update(now, rate(p.up_samples))
        self.top_rate = max(self.top_rate, up)

    def rate(self):
        return rate(self.rates)

    def room(self):
        """Pieces kept to serve: upload.keep seconds of them (capped), and no less
        than start_behind, nor than a viewer has waiting: those are in memory
        for viewers anyway. 0: none."""
        if not (keep := cfg.upload.keep):
            return 0
        keep = max(keep, cfg.stream.start_behind)
        return min(
            MAX_UPLOAD_PIECES, max(math.ceil(keep / self.secs()), self.waiting())
        )

    def keep(self, idx, piece, ts):
        room = self.room()
        if not cfg.upload.enabled or room <= 0 or idx in self.store:
            return
        self.store[idx] = (ts, piece)
        self.tell(HAVE, idx)
        while len(self.store) > room:
            old = min(self.store)
            del self.store[old]
            self.tell(LOST, old)

    def drop(self):
        for idx in list(self.store):
            self.tell(LOST, idx)
        self.store.clear()

    def tell(self, kind, idx):
        for p in self.connected.values():
            if p.since is not None and p.writer:
                p.send(kind, struct.pack(">Q", idx))

    def bitfield(self):
        """BITFIELD payload for the pieces we hold, or None."""
        if not self.store or not self.serving:
            return None
        last = max(self.store)
        # cap the span to MAX_BITFIELD: a huge gap in piece numbers would
        # otherwise allocate a huge bytearray (and peers reject larger ones)
        first = max(min(self.store), last - MAX_BITFIELD + 1)
        bits = bytearray((last - first + 8) // 8)
        for i in self.store:
            if i >= first:
                bits[(i - first) >> 3] |= 0x80 >> ((i - first) & 7)
        return struct.pack(">QI", first, last - first + 1) + bytes(bits)

    def chunk(self, idx, chunk):
        """(source time, data) of a chunk we can serve, or None."""
        found = self.store.get(idx)
        if found is None or not self.serving or not 0 <= chunk < self.t.n_chunks:
            return None
        ts, piece = found
        return ts, piece[chunk * self.t.chunk_len : (chunk + 1) * self.t.chunk_len]

    def _stream_bitrate(self):
        """Real stream bitrate (bytes/s) from measured pace, for scale-invariant overload."""
        size = getattr(self.t, "piece_len", None) or getattr(self.t, "content_len", 0)
        return size / max(self.secs(), 0.05)

    def _adjust_slots(self, now, unchoked, choked):
        """AIMD auto-sizing of upload slots from rolling median chunk latency and
        queued-peer throughput vs stream bitrate (with BITRATE_MARGIN headroom)."""
        # ignore samples from before the last shrink so residual backlog doesn't
        # cause a second back-to-back shrink
        since = max(now - RECHOKE_EVERY, self.shrunk_at)
        bitrate = self._stream_bitrate()
        peer_dts = []
        queued_under = 0
        active_asking = 0
        peers_cancelling = 0
        for p in unchoked:
            dts = [dt for t, dt in getattr(p, "up_latencies", ()) if t > since]
            uploads = getattr(p, "uploads", ())
            if uploads:
                req_at = getattr(p, "upload_at", {}).get(uploads[0])
                if req_at is not None and req_at > self.shrunk_at:
                    dts.append(max(0.0, now - req_at))
            if dts:
                active_asking += 1
                p_med = statistics.median(dts)
                peer_dts.append(p_med)
                samples = getattr(p, "up_samples", ())
                p_rate = rate(samples) if samples else 0
                if (
                    len(uploads) >= CONGESTED_QUEUE or p_med > CONGESTED_DT
                ) and p_rate < BITRATE_MARGIN * bitrate:
                    queued_under += 1
            if any(ct > since for ct in getattr(p, "up_cancels", ())):
                peers_cancelling += 1
        med_dt = statistics.median(peer_dts) if peer_dts else 0.0
        rate_limited = (now - self.throttled_at) <= RECHOKE_EVERY
        congested = (
            (active_asking >= 2 and queued_under * 2 >= active_asking)
            or (active_asking == 1 and queued_under == 1 and med_dt > 0.8)
            or (len(peer_dts) >= 2 and med_dt > HIGH_DT)
            or (peers_cancelling >= 2)
            or (rate_limited and queued_under >= 1)
        )
        cap = max(MIN_AUTO_SLOTS, cfg.peers.max_peers)
        if congested and self.auto_slots > MIN_AUTO_SLOTS:
            self.auto_slots = max(
                MIN_AUTO_SLOTS,
                min(self.auto_slots - 1, math.floor(self.auto_slots * SHRINK_FACTOR)),
            )
            self.shrunk_at = now
        elif (
            not congested
            and now - self.shrunk_at >= SHRINK_COOLDOWN
            and choked
            and queued_under == 0
            and med_dt < CLEAR_DT
            and not rate_limited
            and self.auto_slots < cap
        ):
            self.auto_slots += 1
        self.auto_slots = min(self.auto_slots, cap)
        return self.auto_slots

    def rechoke(self):
        """Who may download from us: automatic AIMD slot count when upload.slots == 0
        (default), or fixed upload.slots otherwise. Reconsidered every RECHOKE_EVERY
        seconds; in between, only a free slot is filled so requests aren't lost."""
        now = time.monotonic()
        up = cfg.upload
        peers = [p for p in self.connected.values() if p.since is not None]
        auto = up.slots == 0
        slots = 0 if not up.enabled else (self.auto_slots if auto else up.slots)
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
        if now - self.rechoked_at < RECHOKE_EVERY and len(open_) <= slots:
            for a in self.turns:  # only fill free slots
                p = here[a]
                if len(open_) >= slots:
                    break
                if p.wants and p.am_choking:
                    p.choke(False)
                    open_.append(p)
            return
        self.rechoked_at = now
        wanting = [p for p in peers if p.wants]
        choked = [p for p in wanting if p.am_choking]
        if up.enabled and auto:
            slots = self._adjust_slots(now, open_, choked)
        if now - self.turned_at >= OPTIMISTIC_EVERY:
            self.turned_at = now
            # the next one waiting goes first: its turn
            for k, a in enumerate(self.turns[1:], 1):
                if here[a].wants and here[a].am_choking:
                    self.turns = self.turns[k:] + self.turns[:k]
                    break
        rates = {
            p.addr: (getattr(p, "recent_rate", None) or p.rate)(now) or 0
            for p in wanting
        }
        feeding = [p for p in wanting if rates[p.addr] >= MIN_RATE * 1000]
        feeding.sort(key=lambda p: -rates[p.addr])
        if auto:
            opt = 0 if not choked else max(1, slots // 4)
            keep_slots = max(0, slots - opt)
            chosen = feeding[:keep_slots]
            if len(chosen) < keep_slots:
                # continuity: keep peers actively downloading from us; demote idle ones
                active = [
                    p
                    for p in open_
                    if p.wants
                    and p not in chosen
                    and now - getattr(p, "last_upload_req", -1e9) <= IDLE_UPLOADER
                ]
                active.sort(
                    key=lambda p: (
                        -(rate(p.up_samples) if getattr(p, "up_samples", None) else 0)
                    )
                )
                chosen.extend(active[: keep_slots - len(chosen)])
            # optimistic slots prefer waiting (choked) peers first so idle ones yield
            for a in self.turns:
                if len(chosen) >= slots:
                    break
                p = here[a]
                if p.wants and p.am_choking and p not in chosen:
                    chosen.append(p)
            for a in self.turns:
                if len(chosen) >= slots:
                    break
                p = here[a]
                if p.wants and p not in chosen:
                    chosen.append(p)
        else:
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
            UPLOAD_CLOCK[0] = 0.0
            return
        now = time.monotonic()
        start = max(UPLOAD_CLOCK[0], now)
        cost = n / rate
        UPLOAD_CLOCK[0] = start + cost
        if start > now:
            self.throttled_at = now
            try:
                await asyncio.sleep(start - now)
            except asyncio.CancelledError:
                UPLOAD_CLOCK[0] = max(time.monotonic(), UPLOAD_CLOCK[0] - cost)
                raise
