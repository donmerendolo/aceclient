"""Uploading: the recent pieces we hold, as the peers we got them from had them
(content + signature, and the time the source made them), and who gets them."""

import asyncio
import collections
import math
import random
import struct
import time

from .config import cfg
from .pace import rate
from .wire import HAVE, LOST, MAX_BITFIELD

# who gets the slots, as BitTornado's choker (method 1): those sending us the
# most right now, all slots but one; that one, and any left over, in turn among
# the rest, moving on every OPTIMISTIC_EVERY seconds, so newcomers get to show
# whether they give back. Slots are reconsidered every RECHOKE_EVERY seconds (a
# free one is filled at once), not every second
RECHOKE_EVERY = 10.0
OPTIMISTIC_EVERY = 30.0
MIN_RATE = 1.0  # KB/s a peer must send us to be preferred
MAX_UPLOAD_PIECES = 256  # upper bound on pieces kept in RAM to upload

UPLOAD_CLOCK = [0.0]  # when the upload rate limit lets the next chunk go, all channels


class Uploads:
    """connected: the swarm's peers (shared, by address); secs: seconds per piece,
    as best known."""

    def __init__(self, t, connected, secs):
        self.t, self.connected, self.secs = t, connected, secs
        self.store = {}  # piece -> (source time, piece with signature): to upload
        self.uploaded = 0  # bytes of chunks sent to peers
        self.turns = []  # peer addresses, in the order slots go round
        self.rechoked_at, self.turned_at = -1e9, time.monotonic()
        self.rates = collections.deque(maxlen=6)  # (time, uploaded) once a second
        self.top_rate = 0

    def sample(self, now):
        """Once a second: the upload rate, and the store if uploading was turned off."""
        if self.store and not cfg.upload.enabled:
            self.drop()
        self.rates.append((now, self.uploaded))
        for p in self.connected.values():  # each peer's too, shown in /status
            p.up_samples.append((now, p.uploaded))
        self.top_rate = max(self.top_rate, rate(self.rates))

    def rate(self):
        return rate(self.rates)

    def room(self):
        """Pieces kept to serve: upload.keep seconds of them (capped)."""
        return min(MAX_UPLOAD_PIECES, max(0, math.ceil(cfg.upload.keep / self.secs())))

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
        if not self.store:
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
        if found is None or not 0 <= chunk < self.t.n_chunks:
            return None
        ts, piece = found
        return ts, piece[chunk * self.t.chunk_len : (chunk + 1) * self.t.chunk_len]

    def rechoke(self):
        """Who may download from us (upload.slots of the interested peers), as
        BitTornado's choker does with its method 1 (the official engine defaults to
        2: those taking the most from it): the ones sending us the most right now, all slots but one; that one, and any left over, to the rest in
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
        if now - self.turned_at >= OPTIMISTIC_EVERY:
            self.turned_at = now
            # the next one waiting goes first: its turn
            for k, a in enumerate(self.turns[1:], 1):
                if here[a].wants and here[a].am_choking:
                    self.turns = self.turns[k:] + self.turns[:k]
                    break
        wanting = [p for p in peers if p.wants]
        rates = {
            p.addr: (getattr(p, "recent_rate", None) or p.rate)(now) or 0
            for p in wanting
        }
        feeding = [p for p in wanting if rates[p.addr] >= MIN_RATE * 1000]
        feeding.sort(key=lambda p: -rates[p.addr])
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
            try:
                await asyncio.sleep(start - now)
            except asyncio.CancelledError:
                UPLOAD_CLOCK[0] = max(time.monotonic(), UPLOAD_CLOCK[0] - cost)
                raise
