"""One connection to a peer, speaking Ace's wire protocol."""

import asyncio
import collections
import contextlib
import ipaddress
import logging
import math
import socket
import struct
import time

from . import collect
from .config import cfg
from .net import source
from .pace import Smooth
from .trackers import usable
from .wire import (
    BITFIELD,
    BROADCAST_V2,
    CANCEL,
    CHOKE,
    CLOSE,
    EXTEND,
    GET_PEERS,
    HANDSHAKE_LEN,
    HAVE,
    HP_REQUEST,
    INTERESTED,
    LOST,
    MAX_BITFIELD,
    MSG_NAMES,
    MYINFO,
    NOT_INTERESTED,
    PEERS,
    PEX_V5,
    PIECE,
    PING,
    PONG,
    PROTOCOL,
    REQUEST,
    UNCHOKE,
    decode_bitfield,
    decode_extend,
    decode_have,
    decode_myinfo,
    pex_message,
    pex_peers,
)

log = logging.getLogger("ace")

CONNECT_TIMEOUT = 4.0
# TCP up but no handshake for this long: give up. Real peers answer in well
# under a second; some VPNs accept connections to unreachable peers themselves
HANDSHAKE_TIMEOUT = 5.0
READ_TIMEOUT = 120.0  # a peer that sends nothing this long is dropped
KEEPALIVE = 30.0  # seconds between keep-alives we send
MAX_INFLIGHT = 50  # chunk requests outstanding per peer; the engine uses 50
RATE_WINDOW = 5.0  # seconds a peer's delivery speed is measured over
# what a peer may send: limits on its data (everything from outside is hostile)
MAX_MESSAGE = 1 << 21  # bytes
MIN_PING_INTERVAL = 5.0  # peers PING every ~10 s; more often is abuse
MIN_PEX_INTERVAL = 15.0  # peers send PEERS ~1/min; faster is spam
PEX_EVERY = 60.0  # we send PEERS as often as the engine (pex_interval)
MAX_PEX = 50  # peers in one PEERS, as the engine (pex_max_peers)
MAX_PONG = 4 << 20  # hard cap on PONG padding regardless of declared bitrate
MAX_REQUESTS = 256  # chunk requests it may have queued with us
MYINFO_KEYS_KEEP = (b"r", b"k")  # only MYINFO keys aceclient actually reads


class Duplicate(ConnectionError):
    """The other end is us, or a peer we already have a connection with."""


class Closed(ConnectionError):
    """It said it is hanging up (CLOSE): an engine does so at once to whoever
    connects while it is full (measured: an official emitter with no room
    sends its handshake, PEERS and CLOSE, and hangs up 10 s later)."""


class Peer:
    def __init__(self, swarm, addr, incoming=False):
        self.swarm, self.addr, self.incoming = swarm, addr, incoming
        self.peer_id = None
        self.asked_chunks = self.got_chunks = self.got_bytes = 0  # diagnostics
        self.have, self.choked, self.pending = (
            set(),
            True,
            {},
        )  # pending: piece -> request time
        self.writer = None
        self.info = {}  # its MYINFO integer stats we use (r, k)
        self.node_type = None  # from its extended handshake (nt): 2 is the emitter
        self.got_extend = False  # accepted its extended handshake once
        self.asked_peers = False  # sent it GET_PEERS
        self.version = None  # its engine version (extended handshake v)
        self.listen_port = None  # where it takes connections (extended handshake p)
        self.private = False  # a node that wants to stay unknown (pn): never passed on
        self.sent_pex = -PEX_EVERY  # when we last sent it PEERS
        self.queue = (
            collections.deque()
        )  # (piece, chunk) assigned but not yet requested
        self.inflight = set()  # (piece, chunk) requested, awaiting data
        self.seen = collections.Counter()  # message ids received, for diagnostics
        self.origins = set()  # BROADCAST_V2 originators (and kinds) it passed on
        self.started = time.monotonic()  # connection attempt began
        self.last_ping = -MIN_PING_INTERVAL
        self.last_pex = -MIN_PEX_INTERVAL
        self.tcp_at = None  # when the TCP connection was up
        self.since = None  # when the handshake completed
        # uploading: we choke everyone until it asks (INTERESTED) and gets a slot
        self.am_choking, self.wants = True, False
        self.uploads = collections.deque()  # (piece, chunk) it asked us for
        self.upload_at = {}  # (piece, chunk) -> monotonic time REQUEST arrived
        self.up_latencies = collections.deque(maxlen=64)  # (done_at, wait_secs)
        self.up_cancels = collections.deque(maxlen=32)  # monotonic times of CANCELs
        self.last_upload_req = -1e9  # monotonic time it last asked us for a chunk
        self.upload_ready = asyncio.Event()
        self.uploaded = 0  # bytes of chunks sent to it
        self.up_samples = collections.deque(maxlen=6)  # (time, uploaded) once a second
        self.down_samples = collections.deque(
            maxlen=6
        )  # (time, got_bytes) once a second
        self.up_smooth = Smooth()
        self.down_smooth = Smooth()
        self.said_lagging = False  # logged that it lags
        self.lagging = False  # taken to be watching in time shift (see Swarm)
        self.deliveries = collections.deque()  # (time, bytes) of chunks it sent us
        self.delivery_bytes = 0  # running sum of bytes currently in deliveries
        self.last_rate = None  # its speed when last measured (see rate)
        self.slow = 0  # pieces in a row it was too slow with (timed out, beaten)
        self.inflight_cap = MAX_INFLIGHT  # chunk requests out, set by speed
        self.made_at = None  # when the source made the last piece it sent us

    @property
    def newest_known(self):
        """The newest piece it says (MYINFO r) it knows of, if it said."""
        r = self.info.get(b"r")
        return r if isinstance(r, int) and r >= 0 else None

    @property
    def lag(self):
        """Pieces its newest is behind the source's newest, by its own account."""
        r = self.newest_known
        return r - max(self.have) if r is not None and self.have else None

    @property
    def is_emitter(self):
        """The source node itself, as its extended handshake says (nt 2). Not MYINFO
        u: support nodes (nt 3) send that too."""
        return self.node_type == 2

    @property
    def is_support(self):
        """An Ace support node, as its extended handshake says (nt 3)."""
        return self.node_type == 3

    @property
    def is_bootstrap(self):
        """A bootstrap node, as its extended handshake says (nt 4)."""
        return self.node_type == 4

    def delivered(self, now, n):
        """Record a requested chunk delivery of n bytes at monotonic time now."""
        self.deliveries.append((now, n))
        self.delivery_bytes += n

    def rate(self, now):
        """Bytes per second it delivered over the last peers.rate_window seconds,
        while it had something to deliver. None: unknown (it never delivered, and
        hasn't been asked for long). An idle peer isn't slow: it keeps the speed it
        last showed. One asked for a whole window that delivered nothing is 0."""
        window = RATE_WINDOW
        while self.deliveries and now - self.deliveries[0][0] > window:
            _, n = self.deliveries.popleft()
            self.delivery_bytes -= n
        if not self.deliveries:
            self.delivery_bytes = 0
            asked = min(self.pending.values(), default=None)
            if asked is not None and now - asked > window:
                return 0.0
            return self.last_rate
        # over the time it has actually been delivering, if less: a peer that just
        # started isn't taken for slow (it would get only the minimum, and stay so);
        # and only up to its last delivery if it has nothing to do now
        end = now if self.pending else self.deliveries[-1][0]
        span = min(window, max(1.0, end - self.deliveries[0][0]))
        self.last_rate = self.delivery_bytes / span
        return self.last_rate

    def recent_rate(self, now):
        """Bytes per second actually delivered in the last RATE_WINDOW seconds
        (0 when silent or choked). Used for tit-for-tat upload slots and /live,
        unlike rate() which keeps last_rate while an unchoked peer is idle."""
        self.rate(now)  # expire old deliveries and refresh delivery_bytes
        if not self.deliveries:
            return 0.0
        span = min(RATE_WINDOW, max(1.0, now - self.deliveries[0][0]))
        return self.delivery_bytes / span

    def _wire(self, way, data, kind=None):
        if hook := getattr(self.swarm, "on_wire", None):
            hook(self.addr, way, data, kind)
        elif rec := getattr(self.swarm, "recorder", None):
            rec.wire(self.addr, way, data, kind=kind or "msg")

    def send(self, msg_id, payload=b""):
        if self.writer.transport.is_closing():
            # it hung up and we haven't read that yet: asyncio would log a
            # "socket.send() raised exception." for every message (dozens, when
            # a late piece's requests go to it at once)
            return
        self.writer.write(struct.pack(">IB", len(payload) + 1, msg_id) + payload)
        self._wire("out", bytes([msg_id]) + payload)

    async def run(self, incoming=None):
        """Outgoing: connect to self.addr. Incoming: (reader, writer, their header).

        The engine, when it is the one connecting, sends its peer id only after
        our handshake arrives, so an incoming header comes without it."""
        sw = self.swarm
        if incoming:
            reader, self.writer, hs = incoming
        else:
            via = source() if cfg.vpn.peers else None
            reader, self.writer = await asyncio.wait_for(
                asyncio.open_connection(*self.addr, local_addr=via),
                CONNECT_TIMEOUT,
            )
        self.tcp_at = time.monotonic()
        try:
            ours = (
                bytes([len(PROTOCOL)])
                + PROTOCOL
                + bytes(8)
                + sw.t.infohash
                + sw.peers.peer_id
            )
            if not self.writer.transport.is_closing():
                self.writer.write(ours)
            self._wire("out", ours, kind="handshake")
            self.send(EXTEND, b"\x00" + sw.handshake(self.addr[0]))
            self.send(INTERESTED)
            if incoming:
                hs += await asyncio.wait_for(reader.readexactly(20), HANDSHAKE_TIMEOUT)
            else:
                hs = await asyncio.wait_for(
                    reader.readexactly(HANDSHAKE_LEN), HANDSHAKE_TIMEOUT
                )
            self._wire("in", hs, kind="handshake")
            if hs[1 : 1 + len(PROTOCOL)] != PROTOCOL or hs[26:46] != sw.t.infohash:
                raise ConnectionError("bad handshake")
            self.peer_id = hs[46:66]
            if self.peer_id == sw.peers.peer_id:
                raise Duplicate("that's us")
            if any(
                p is not self and p.peer_id == self.peer_id
                for p in sw.connected.values()
            ):
                raise Duplicate("already connected to this peer")
            log.info(
                "connected to %s:%d%s", *self.addr, " (incoming)" if incoming else ""
            )
            self.since = time.monotonic()
            if bitfield := sw.upload.bitfield():
                self.send(BITFIELD, bitfield)
            keepalive = asyncio.create_task(self.keepalive())
            myinfo = asyncio.create_task(self.myinfo())
            uploader = asyncio.create_task(self.uploader())
            try:
                while True:
                    (n,) = struct.unpack(
                        ">I",
                        await asyncio.wait_for(reader.readexactly(4), READ_TIMEOUT),
                    )
                    if n > MAX_MESSAGE:
                        raise ConnectionError(f"oversized message ({n} bytes)")
                    if n and self.on_message(
                        await asyncio.wait_for(reader.readexactly(n), READ_TIMEOUT)
                    ):
                        if need := getattr(sw, "need_schedule", None):
                            need()
                        else:
                            sw.schedule()
                    await asyncio.wait_for(self.writer.drain(), READ_TIMEOUT)
            finally:
                for task in (keepalive, myinfo, uploader):
                    task.cancel()
                await asyncio.gather(
                    keepalive, myinfo, uploader, return_exceptions=True
                )
        finally:
            self.writer.close()

    async def myinfo(self):
        while True:  # like the official engine: our stats, every second
            self.send(MYINFO, self.swarm.myinfo())
            if time.monotonic() - self.sent_pex >= PEX_EVERY:
                self.send_peers()
            await asyncio.sleep(1)

    def send_peers(self):
        """Tell it of the peers we are connected to (PEERS), as the engine does
        every minute and when asked (GET_PEERS). Only to engines that read this
        version of the message, and only peers it may dial: none more local than
        it, none that asked to stay unknown, each at the port it listens on."""
        if self.version is None:
            return  # its handshake will say whether it reads them
        self.sent_pex = time.monotonic()
        if self.version <= PEX_V5:
            return
        try:
            ref = ipaddress.ip_address(self.addr[0])
        except ValueError:
            return
        peers = []
        for p in list(self.swarm.connected.values()):
            port = p.listen_port if p.incoming else p.addr[1]
            if (
                p is self
                or p.since is None
                or p.peer_id is None
                or p.private
                or p.node_type not in (None, 1, 2)  # Ace's own nodes: theirs to tell
                or not port
                or not usable([(p.addr[0], port)], ref)
            ):
                continue
            try:
                socket.inet_aton(p.addr[0])  # the message holds IPv4 only
            except OSError:
                continue
            oldest, newest = min(p.have, default=0), max(p.have, default=0)
            kind, reached = p.node_type or 1, int(not p.incoming)
            peers.append((p.addr[0], port, kind, p.peer_id, reached, oldest, newest))
            if len(peers) == MAX_PEX:
                break
        if peers:
            self.send(PEERS, pex_message(peers))
            log.debug("told %s:%d of %d peers (PEERS)", *self.addr, len(peers))

    async def uploader(self):
        """Send the chunks it asked for, in order, within the upload rate limit."""
        try:
            while True:
                await self.upload_ready.wait()
                while self.uploads and not self.am_choking:
                    req = self.uploads.popleft()
                    req_at = self.upload_at.pop(req, None)
                    idx, chunk = req
                    if (found := self.swarm.upload.chunk(idx, chunk)) is None:
                        continue  # no longer kept
                    ts, data = found
                    await self.swarm.upload.throttle(len(data))
                    if self.am_choking or self.writer.transport.is_closing():
                        break
                    if not self.swarm.upload.serving:  # changed while throttled
                        continue
                    self.send(PIECE, struct.pack(">QdH", idx, ts, chunk) + data)
                    self.uploaded += len(data)
                    self.swarm.upload.uploaded += len(data)
                    await asyncio.wait_for(self.writer.drain(), READ_TIMEOUT)
                    if req_at is not None:
                        done = time.monotonic()
                        self.up_latencies.append((done, max(0.0, done - req_at)))
                self.upload_ready.clear()
        except (ConnectionError, OSError):
            self.writer.close()

    def choke(self, choking):
        if choking != self.am_choking:
            self.am_choking = choking
            self.send(CHOKE if choking else UNCHOKE)
            if choking:
                self.uploads.clear()  # as in BitTorrent: requests die with a choke
                self.upload_at.clear()

    async def keepalive(self):
        while True:
            await asyncio.sleep(KEEPALIVE)
            if not self.writer.transport.is_closing():
                self.writer.write(bytes(4))

    def on_message(self, m):
        """Handle one message; returns True when the scheduler should run."""
        self._wire("in", m)
        k = m[0]
        self.seen[k] += 1
        if k == MYINFO:
            if info := decode_myinfo(m):
                for key in MYINFO_KEYS_KEEP:
                    v = info.get(key)
                    if isinstance(v, int) and not isinstance(v, bool):
                        self.info[key] = v
            return False
        if k == EXTEND:
            if self.got_extend:
                return False  # one extended handshake per peer: ignore spam
            hs = decode_extend(m)
            if hs is not None:
                self.got_extend = True
                # its handshake says the source's newest piece (lsp) before its first
                # MYINFO does, and before its pieces could be taken for the live edge
                if isinstance(hs.get(b"lsp"), int) and not isinstance(
                    hs.get(b"lsp"), bool
                ):
                    self.info.setdefault(b"r", hs[b"lsp"])
                v = hs.get(b"v")
                if isinstance(v, int) and not isinstance(v, bool):
                    self.version = v
                p = hs.get(b"p")
                if isinstance(p, int) and not isinstance(p, bool) and 0 < p < 65536:
                    self.listen_port = p
                self.private = hs.get(b"pn") == 1
                if isinstance(v, int) and v > PEX_V5 and not self.asked_peers:
                    # its peers now, not in up to a minute: as many as the engine asks
                    # for (50), its known peers too, with the ports they can be reached
                    # at. Once: a repeated handshake asks nothing more
                    self.asked_peers = True
                    self.send(GET_PEERS, struct.pack(">iibbb", 1, 50, 1, 1, 0))
                if isinstance(hs.get(b"nt"), int) and not isinstance(
                    hs.get(b"nt"), bool
                ):
                    self.node_type = hs[b"nt"]
                    collect.node(
                        self.swarm,
                        self.addr,
                        self.node_type,
                        *(
                            v
                            if isinstance(v := hs.get(key), int)
                            and not isinstance(v, bool)
                            else None
                            for key in (b"v", b"platform")
                        ),
                    )
                    if self.is_emitter:
                        log.info("peer %s:%d is the emitter", *self.addr)
                    elif self.is_support:
                        log.info("peer %s:%d is a support node", *self.addr)
                    elif self.is_bootstrap:
                        log.info("peer %s:%d is a bootstrap node", *self.addr)
            return False
        if k == GET_PEERS:  # it wants our PEERS now: no more often than it may send
            if time.monotonic() - self.sent_pex >= MIN_PEX_INTERVAL:
                self.send_peers()
            return False
        if k == PEERS:
            log.debug("peer %s:%d sent PEERS %s", *self.addr, m[1:2049].hex())
            now = time.monotonic()
            if now - self.last_pex < MIN_PEX_INTERVAL:
                return False
            self.last_pex = now
            self.swarm.peers.from_pex(self.addr, pex_peers(m[1:]))
            return False
        if k == BROADCAST_V2:
            # nothing uses them: [collect] keeps who originated each kind, the first
            # time this peer passes it on (the emitter's LAST_PIECE_V2 come with
            # every piece); of the other kinds, each different one
            key = m[9:35] + (m[43:44] if m[43:44] == b"\x04" else m[43:])
            if len(m) >= 44 and key not in self.origins and len(self.origins) < 16:
                self.origins.add(key)
                collect.broadcast(self.swarm, self.addr, m)
            return False
        if k == CLOSE:  # we hang up now: it won't send anything more
            log.info(
                "peer %s:%d hung up (CLOSE)%s",
                *self.addr,
                ", full: it passed on its peers" if self.seen[PEERS] else "",
            )
            raise Closed("it hung up")
        if k == PIECE:
            if len(m) < 19:
                return False
            idx, ts, chunk = struct.unpack(">QdH", m[1:19])
            if math.isfinite(ts):  # shown in /live: how old what it gives is
                self.made_at = ts
            key = (idx, chunk)
            if key in self.inflight:
                self.inflight.discard(key)
                on_chunk = getattr(self.swarm, "on_chunk", None) or (
                    self.swarm.pieces.got_chunk
                )
                done = on_chunk(self, idx, chunk, m[19:], ts)
            else:
                return False
            self.pump()
            return done
        if k == HAVE:
            idx = decode_have(m)
            if idx is None or idx in self.have or len(self.have) >= MAX_BITFIELD:
                return False
            self.have.add(idx)
        elif k == LOST:  # never ask for these again; drop any request already out
            changed = False
            limit = min(len(m) - 7, 1 + 8 * MAX_BITFIELD)
            for i in range(1, limit, 8):
                (idx,) = struct.unpack(">Q", m[i : i + 8])
                if idx in self.have:
                    self.have.discard(idx)
                    changed = True
                if idx in self.pending:
                    self.forget(idx)
                    changed = True
            return changed
        elif k == BITFIELD:
            bf = decode_bitfield(m, MAX_BITFIELD - len(self.have))
            if bf is None:
                return False  # malformed or absurd: ignore rather than drop the peer
            first, count, bits = bf
            self.have.update(
                first + i for i in range(count) if bits[i >> 3] & (0x80 >> (i & 7))
            )
        elif k == CHOKE:
            self.choked = True
            for idx in list(self.pending):
                self.forget(idx)
        elif k == UNCHOKE:
            self.choked = False
        elif k in (INTERESTED, NOT_INTERESTED):
            self.wants = k == INTERESTED
            self.swarm.upload.rechoke()
        elif k in (REQUEST, HP_REQUEST) and len(m) >= 11:
            idx, chunk = struct.unpack(">QH", m[1:11])
            if self.am_choking:
                pass
            elif self.swarm.upload.chunk(idx, 0) is None:
                # as the engine: so it asks someone else now, not after its timeout.
                # Not to one that floods us with requests and never reads the replies
                w = self.writer
                if w is None or w.transport.get_write_buffer_size() < 1 << 20:
                    self.send(LOST, struct.pack(">Q", idx))
            elif (
                len(self.uploads) < MAX_REQUESTS
                and self.swarm.upload.chunk(idx, chunk) is not None
            ):
                now = time.monotonic()
                req = (idx, chunk)
                self.last_upload_req = now
                self.upload_at.setdefault(req, now)
                self.uploads.append(req)
                self.upload_ready.set()
        elif k == CANCEL and len(m) >= 11:
            req = struct.unpack(">QH", m[1:11])
            with contextlib.suppress(ValueError):
                self.uploads.remove(req)
                self.upload_at.pop(req, None)
                if not self.am_choking:
                    self.up_cancels.append(time.monotonic())
        elif k == PING:  # bandwidth probe, sent every ~10 s
            if len(m) < 9:
                return False
            # the PONG must carry exactly the requested padding (~1-2 s of the stream's
            # bitrate): a short one gets us disconnected. Bigger or more frequent
            # requests than real peers make would just have us upload for nothing.
            _seq, size = struct.unpack(">II", m[1:9])
            log.debug("PING from %s:%d asks for %d bytes", *self.addr, size)
            if size > min(max(4 * self.swarm.t.bitrate, 1 << 20), MAX_PONG):
                raise ConnectionError(f"absurd PING size {size}")
            now = time.monotonic()
            if now - self.last_ping < MIN_PING_INTERVAL:
                raise ConnectionError("PINGs too often")
            w = self.writer
            if w is not None and w.transport.get_write_buffer_size() >= 1 << 20:
                raise ConnectionError("PING while write buffer is full")
            self.last_ping = now
            self.send(PONG, m[1:9] + bytes(size))
            return False
        elif k not in MSG_NAMES and self.seen[k] <= 4:
            collect.unknown(self.swarm, self.addr, m)  # its first few, to learn it
        return k in (HAVE, LOST, BITFIELD, CHOKE, UNCHOKE)

    def request(self, idx, chunks=None, first=False):
        """Assign a piece to this peer (or only some of its chunks: the ones still
        missing, when it is asked as a second peer); they go out as the pipeline
        drains, or before anything else queued with first (priority)."""
        self.pending[idx] = time.monotonic()
        wanted = range(self.swarm.t.n_chunks) if chunks is None else chunks
        if first:
            self.queue.extendleft((idx, c) for c in reversed(list(wanted)))
        else:
            self.queue.extend((idx, c) for c in wanted)
        self.pump()

    def pump(self):
        cap = min(self.inflight_cap, MAX_INFLIGHT)
        while self.queue and len(self.inflight) < cap:
            req = self.queue.popleft()
            if req[0] in self.pending:
                self.inflight.add(req)
                self.send(REQUEST, struct.pack(">QH", *req))
                self.asked_chunks += 1

    def forget(self, idx, cancel=False):
        """Stop expecting a piece from this peer (done elsewhere, timed out, choked);
        with cancel, tell it to drop the chunk requests still out."""
        self.pending.pop(idx, None)
        self.queue = collections.deque(r for r in self.queue if r[0] != idx)
        if cancel and self.writer:
            for r in self.inflight:
                if r[0] == idx:
                    self.send(CANCEL, struct.pack(">QH", *r))
        self.inflight = {r for r in self.inflight if r[0] != idx}
