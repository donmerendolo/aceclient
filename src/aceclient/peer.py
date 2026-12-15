"""One connection to a peer, speaking Ace's wire protocol."""

import asyncio
import binascii
import collections
import contextlib
import logging
import math
import socket
import struct
import time

from . import collect
from .bencode import bdecode
from .config import cfg
from .net import source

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
MAX_BITFIELD = 1 << 16  # pieces it may say it has (BITFIELD and HAVE)
MIN_PING_INTERVAL = 5.0  # peers PING every ~10 s; more often is abuse
MIN_PEX_INTERVAL = 15.0  # peers send PEERS ~1/min; faster is spam
MAX_PONG = 4 << 20  # hard cap on PONG padding regardless of declared bitrate
MAX_REQUESTS = 256  # chunk requests it may have queued with us
MYINFO_KEYS_KEEP = (b"r", b"k")  # only MYINFO keys aceclient actually reads

PROTOCOL = b"AceStreamProtocol"
HEADER_LEN = 1 + len(PROTOCOL) + 8 + 20  # + reserved bytes and infohash
HANDSHAKE_LEN = HEADER_LEN + 20  # + peer id
CHOKE, UNCHOKE, INTERESTED, HAVE, BITFIELD, REQUEST, PIECE, EXTEND, PING, PONG = (
    0,
    1,
    2,
    4,
    5,
    6,
    7,
    0x14,
    0x22,
    0x23,
)
NOT_INTERESTED, CANCEL = 3, 8
CLOSE = 0x0D  # peer is hanging up (no payload)
MYINFO = 0x0B  # bencoded stats, sent about once a second
LOST = 0x0A  # peer hasn't (or no longer has) a piece: asked or announced before
PEERS = 0x0C  # the peers it is connected to (PEX), about once a minute
BROADCAST_V2 = 0x24  # a notice passed on through the swarm, with who originated it
GET_PEERS = 0x26  # ask for a PEERS now: version 1, max count, use cache, external port, extended
PEX_V5 = 3012599  # engine versions above this answer GET_PEERS (docs/protocolo.md)
PIECE_HEADER = 1 + 8 + 8 + 2  # id, index, timestamp, chunk


def decode_have(m):
    """Piece index from a HAVE message, or None."""
    return struct.unpack(">Q", m[1:9])[0] if len(m) >= 9 else None


def decode_bitfield(m, max_count=MAX_BITFIELD):
    """(first, count, bits) from a BITFIELD message, or None if malformed/oversized."""
    if len(m) < 13:
        return None
    first, count = struct.unpack(">QI", m[1:13])
    bits = m[13:]
    if count > len(bits) * 8 or count > max_count:
        return None
    return first, count, bits


def decode_myinfo(m):
    """Bencoded dict from a MYINFO message, or None."""
    if len(m) >= 4096:
        return None
    try:
        info = bdecode(m[1:])
    except (ValueError, IndexError, TypeError, RecursionError):
        return None
    return info if isinstance(info, dict) else None


def decode_extend(m):
    """Bencoded dict from an EXTEND handshake (sub-id 0), or None."""
    if len(m) <= 2 or m[1] != 0 or len(m) >= 1 << 16:
        return None
    try:
        hs = bdecode(m[2:])
    except (ValueError, IndexError, TypeError, RecursionError):
        return None
    return hs if isinstance(hs, dict) else None


def decode_broadcast(m):
    """(origin_addr, origin_id_hex, kind, ttl) from a BROADCAST_V2 message, or None."""
    if len(m) < 44:
        return None
    port = int.from_bytes(m[13:15], "big")
    return (
        f"{socket.inet_ntoa(m[9:13])}:{port}",
        m[15:35].hex(),
        m[43],
        int.from_bytes(m[5:7], "big"),
    )


def valid_chunk(t, chunk, data):
    """Whether chunk index and byte length match transport t."""
    if not 0 <= chunk < t.n_chunks:
        return False
    size = min(t.chunk_len, t.piece_len - chunk * t.chunk_len)
    return len(data) == size


def pex_peers(m):
    """(host, port, peer id) of each peer in a PEERS message: the ones its sender
    is connected to, us included. The layout was measured against the official
    engine (docs/protocolo.md); a message that doesn't fit it, or whose CRC32 of
    the entries doesn't match, gives nothing."""
    if len(m) < 16 or m[0] != 5:
        return []
    (count,), (size,) = struct.unpack(">H", m[1:3]), struct.unpack(">I", m[7:11])
    if size < 59 or len(m) != 16 + count * size:
        return []
    crc = binascii.crc32(m[16:])  # the engine stores one past 2**31 as 2**31 - crc
    if struct.unpack(">I", m[11:15])[0] != (
        crc if crc < 1 << 31 else (1 << 31) - crc
    ) % (1 << 32):
        return []
    return [
        (
            socket.inet_ntoa(m[i + 11 : i + 15]),
            int.from_bytes(m[i + 15 : i + 17]),
            m[i + 39 : i + 59],
        )
        for i in range(16, len(m), size)
    ]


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
        self.kicked = False  # we hung up to reconnect: see kick()
        self.info = {}  # its MYINFO integer stats we use (r, k)
        self.node_type = None  # from its extended handshake (nt): 2 is the emitter
        self.got_extend = False  # accepted its extended handshake once
        self.asked_peers = False  # sent it GET_PEERS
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
        self.upload_ready = asyncio.Event()
        self.uploaded = 0  # bytes of chunks sent to it
        self.up_samples = collections.deque(maxlen=6)  # (time, uploaded) once a second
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

    def kick(self):
        """Hang up on purpose, to reconnect at once (not a failure of the peer)."""
        self.kicked = True
        if self.writer:
            self.writer.close()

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
                keepalive.cancel()
                myinfo.cancel()
                uploader.cancel()
        finally:
            self.writer.close()

    async def myinfo(self):
        while True:  # like the official engine: our stats, every second
            self.send(MYINFO, self.swarm.myinfo())
            await asyncio.sleep(1)

    async def uploader(self):
        """Send the chunks it asked for, in order, within the upload rate limit."""
        try:
            while True:
                await self.upload_ready.wait()
                while self.uploads and not self.am_choking:
                    idx, chunk = self.uploads.popleft()
                    if (found := self.swarm.upload.chunk(idx, chunk)) is None:
                        continue  # no longer kept
                    ts, data = found
                    await self.swarm.upload.throttle(len(data))
                    if self.am_choking or self.writer.transport.is_closing():
                        break
                    self.send(PIECE, struct.pack(">QdH", idx, ts, chunk) + data)
                    self.uploaded += len(data)
                    self.swarm.upload.uploaded += len(data)
                    await asyncio.wait_for(self.writer.drain(), READ_TIMEOUT)
                self.upload_ready.clear()
        except (ConnectionError, OSError):
            self.writer.close()

    def choke(self, choking):
        if choking != self.am_choking:
            self.am_choking = choking
            self.send(CHOKE if choking else UNCHOKE)
            if choking:
                self.uploads.clear()  # as in BitTorrent: requests die with a choke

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
                            hs.get(key) if isinstance(hs.get(key), int) else None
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
        if k == PEERS:
            now = time.monotonic()
            if now - self.last_pex < MIN_PEX_INTERVAL:
                return False
            self.last_pex = now
            self.swarm.peers.from_pex(self.addr, pex_peers(m[1:]))
            return False
        if k == BROADCAST_V2:
            # nothing uses them: [collect] keeps who originated each kind, the first
            # time this peer passes it on (the emitter's come with every piece)
            key = m[9:35] + m[43:44]  # originator's address and peer id, kind
            if len(m) >= 44 and key not in self.origins and len(self.origins) < 8:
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
            if math.isfinite(ts):  # shown in /status: how old what it gives is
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
            for i in range(1, len(m) - 7, 8):
                (idx,) = struct.unpack(">Q", m[i : i + 8])
                self.have.discard(idx)
                if idx in self.pending:
                    self.forget(idx)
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
        elif k == REQUEST and len(m) >= 11:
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
                self.uploads.append((idx, chunk))
                self.upload_ready.set()
        elif k == CANCEL and len(m) >= 11:
            req = struct.unpack(">QH", m[1:11])
            with contextlib.suppress(ValueError):
                self.uploads.remove(req)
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
