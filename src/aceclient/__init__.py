"""Minimal Ace Stream live client.

    aceclient <content_id | file.acelive | http://.../x.acelive> [-o out.ts | --http PORT]
    aceclient --http 6878    # engine-like server: /ace/getstream?id=<content_id>

Writes the MPEG-TS stream to stdout by default (pipe it into mpv/ffplay/vlc).
Protocol notes in the project README.
"""

import argparse
import asyncio
import base64
import collections
import contextlib
import hashlib
import json
import logging
import os
import random
import re
import socket
import string
import struct
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ed25519, padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    PublicFormat,
    load_der_public_key,
)

log = logging.getLogger("ace")

ENGINE_VERSION, ENGINE_CODE = "3.2.11", 3021100
USER_AGENT = "Mozilla/5.0 (Linux) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/75.0.1233.67 Safari/537.36"

# transport file (.acelive): b'AceStreamTransport\x00\x02' + AES-128-CBC(bencoded dict), fixed key/iv
TRANSPORT_MAGIC = b"AceStreamTransport\x00\x02"
TRANSPORT_KEY = bytes.fromhex("a50c4e33a2f48cc50ce275c9ff3a31bf")
TRANSPORT_IV = bytes.fromhex("74e9cdd6391bcbd565f99503313329a3")
# infohash = sha1(bencode([[k, v], ...])) over these keys, in this order, when present
INFOHASH_KEYS = (
    b"name",
    b"authmethod",
    b"pubkey",
    b"piece_length",
    b"chunk_length",
    b"bitrate",
    b"premium",
    b"commerce",
    b"provider_key",
    b"sharing",
    b"private",
    b"license",
)

# content_id -> transport file: GET http://sN.torrentstream.*/gettorrent, request and response are
# "signed" with sha1(payload + fixed secret)
RESOLVE_HOSTS = [
    f"s{n}.torrentstream.{tld}" for n in (1, 2, 3) for tld in ("info", "net", "org")
]
REQUEST_SECRET = b"H!+:H1NnvvX\\x0bS'(;0/A\\nR{${\\n/3%1\\x0b*[r0o>QzNGKkXT@v\\x0b3DN;gx_66L2 {`F0,\\tKm>XoG~iY(\\x0bu]6E}\\t~07&H;9qE1d?d-A7S("
RESPONSE_SECRET = b'CNVU\\\\w5S/HGg"pSzY&O"`uGCD18\\x0cfS|h2H4eJBihWumSD7zSv;8,=z2?<\\tl6ka\\n\\x0c*O<3dzOZ|MT11]f0 Xuc| R"$D;SsYm\\rw*..8h7d4k'

# peer wire protocol
PROTOCOL = b"AceStreamProtocol"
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
CLOSE = 0x0D  # peer is hanging up; payload may say why
LOST = 0x0A  # peer dropped a piece from its window (same payload as HAVE)

START_BEHIND = 8.0  # seconds behind the newest piece to start playing
REQUEST_TIMEOUT = 10.0
STALL_SKIP = 6.0  # skip a piece nobody has after this many seconds
STALL_RESYNC = 15.0  # no progress at all for this long: jump to near the live edge
MAX_INFLIGHT = 50  # chunk requests outstanding per peer; the engine never exceeds 50
WINDOW = 16  # pieces ahead of the playhead we request
OUTLIER = 64  # ignore HAVE claims this many pieces beyond what most peers report
MAX_MESSAGE = 1 << 21  # largest peer message we accept (chunks are 16 KiB)
MAX_PONG = 1 << 24  # sanity limit on the padding a PING may ask us to send back
OUTPUT_BACKLOG = 32  # pieces a slow consumer may lag behind before it is dropped
DEAD_AFTER = 60.0  # no video written for this long: the channel is considered dead
START_DEADLINE = 20.0  # no video at all this long after opening: give up (503)
CONNECT_TIMEOUT = 4.0  # TCP connect to a peer; live peers answer in well under 1 s
MAX_PEERS = 20  # established peer connections
MAX_CONNECTING = 60  # connection attempts in flight (cheap: most just time out)
TRACKER_TIMEOUTS = (2, 3)  # per UDP attempt; live trackers answer in well under 1 s
NO_PEERS_ROUNDS = 1  # tracker rounds after which, if no peer ever answered, give up


class ChannelDead(Exception):
    pass


# ---------------------------------------------------------------- bencode


def bencode(x):
    if isinstance(x, (bool, int)):
        return b"i%de" % x
    if isinstance(x, str):
        x = x.encode()
    if isinstance(x, bytes):
        return b"%d:%s" % (len(x), x)
    if isinstance(x, (list, tuple)):
        return b"l" + b"".join(map(bencode, x)) + b"e"
    if isinstance(x, dict):
        items = sorted(
            (k.encode() if isinstance(k, str) else k, v) for k, v in x.items()
        )
        return b"d" + b"".join(bencode(k) + bencode(v) for k, v in items) + b"e"
    raise TypeError(type(x))


def bdecode(data):
    def dec(i):
        c = data[i : i + 1]
        if c == b"i":
            j = data.index(b"e", i)
            return int(data[i + 1 : j]), j + 1
        if c in (b"l", b"d"):
            i, out = i + 1, []
            while data[i : i + 1] != b"e":
                v, i = dec(i)
                out.append(v)
            return (
                dict(zip(out[::2], out[1::2], strict=False)) if c == b"d" else out
            ), i + 1
        j = data.index(b":", i)
        n = int(data[i:j])
        return data[j + 1 : j + 1 + n], j + 1 + n

    return dec(0)[0]


# ---------------------------------------------------------------- transport file


class Transport:
    def __init__(self, raw):
        if not raw.startswith(TRANSPORT_MAGIC):
            raise ValueError("not an AceStreamTransport v2 file")
        dec = Cipher(algorithms.AES(TRANSPORT_KEY), modes.CBC(TRANSPORT_IV)).decryptor()
        plain = dec.update(raw[len(TRANSPORT_MAGIC) :]) + dec.finalize()
        self.meta = m = bdecode(plain[: -plain[-1]])
        self.content_id = hashlib.sha1(raw).hexdigest()
        self.infohash = hashlib.sha1(
            bencode([[k, m[k]] for k in INFOHASH_KEYS if k in m])
        ).digest()
        self.name = m.get(b"name", b"").decode(errors="replace")
        self.piece_len, self.chunk_len, self.bitrate = (
            m[b"piece_length"],
            m[b"chunk_length"],
            m[b"bitrate"],
        )
        # entries may be lists (announce-list style) or several urls separated by spaces
        self.trackers = list(  # dedupe, keeping order: files often repeat trackers
            dict.fromkeys(
                u
                for t in m.get(b"trackers", [])
                for x in (t if isinstance(t, list) else [t])
                for u in x.decode().split()
            )
        )
        self.pubkey, self.sig_len = None, 0
        if m.get(b"authmethod") == b"RSA":
            self.pubkey = load_der_public_key(m[b"pubkey"])
            self.sig_len = self.pubkey.key_size // 8
        elif m.get(b"authmethod") not in (None, b"None"):
            raise ValueError(f"unsupported authmethod {m.get(b'authmethod')!r}")
        self.content_len = self.piece_len - self.sig_len  # piece = content + signature
        self.n_chunks = -(-self.piece_len // self.chunk_len)

    def verify(self, piece):
        if not self.pubkey:
            return True
        try:
            self.pubkey.verify(
                piece[self.content_len :],
                piece[: self.content_len],
                padding.PKCS1v15(),
                hashes.SHA1(),
            )
            return True
        except InvalidSignature:
            return False


def http_get(url, timeout=10):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def resolve_content_id(cid):
    r = str(random.getrandbits(63))
    q = {
        "_n": ENGINE_VERSION,
        "_p": "linux",
        "_r": r,
        "_v": str(ENGINE_CODE),
        "pid": cid,
    }
    q["_s"] = hashlib.sha1(
        "#".join(f"{k}={v}" for k, v in sorted(q.items())).encode() + REQUEST_SECRET
    ).hexdigest()
    for host in RESOLVE_HOSTS:
        text = ""
        try:
            text = http_get(
                f"http://{host}/gettorrent?{urllib.parse.urlencode(q)}"
            ).decode(errors="replace")
            sig = re.search(r' sig="([0-9a-f]{40})"', text)
            body = text.replace(sig.group(0), "", 1) if sig else text
            root = ET.fromstring(body)
            # trust the file if the server's MAC + our nonce check out, or if it hashes to the id
            signed = (
                bool(sig)
                and root.get("r") == r
                and hashlib.sha1(body.encode() + RESPONSE_SECRET).hexdigest()
                == sig.group(1)
            )
            raw = base64.b64decode(root.findtext("torrent") or "")
            checksum = (root.findtext("checksum") or "").strip().lower()
            if not (signed or cid in (hashlib.sha1(raw).hexdigest(), checksum)):
                raise ValueError(
                    f"unverified response (signed={signed} "
                    f"sha1={hashlib.sha1(raw).hexdigest()} checksum={checksum!r})"
                )
            Transport(raw)  # must parse
            return raw
        except Exception as e:  # noqa: BLE001 - any failure: try the next host
            log.warning(
                "resolve via %s failed: %r; response tail: %r", host, e, text[-300:]
            )
    raise RuntimeError(f"cannot resolve content id {cid}")


# Ace's public channel index (what its search shows): every published channel it
# currently sees alive, with an availability score in [0.75, 1]. Dead ones drop out.
# Downloaded whole, so Ace doesn't learn which channel we are about to watch.
INDEX_URL = "https://api.acestream.me/all?api_version=1&api_key=test_api_key"
INDEX_TTL = 300  # seconds
_index = (0.0, None)  # (fetched at, {infohash hex: (availability, updated_at, name)})


def live_index():
    """Ace's index of live published channels, or None if it can't be fetched."""
    global _index
    fetched, data = _index
    if data is None or time.monotonic() - fetched > INDEX_TTL:
        try:
            items = json.loads(http_get(INDEX_URL, 15))
            data = {
                i["infohash"]: (
                    i.get("availability", 0),
                    i.get("availability_updated_at", 0),
                    i.get("name", ""),
                )
                for i in items
            }
            _index = (time.monotonic(), data)
        except Exception as e:  # noqa: BLE001 - the index is only a hint
            log.warning("cannot fetch Ace's channel index: %r", e)
    return data


def load_source(src):
    src = src.removeprefix("acestream://")
    if re.fullmatch(r"[0-9a-fA-F]{40}", src):
        t = Transport(resolve_content_id(src.lower()))
        t.content_id = src.lower()
        return t
    if src.startswith(("http://", "https://")):
        return Transport(http_get(src))
    with open(src, "rb") as f:
        return Transport(f.read())


# ---------------------------------------------------------------- trackers


def announce_http(url, infohash, peer_id, port):
    q = urllib.parse.urlencode(
        {
            "info_hash": infohash,
            "peer_id": peer_id,
            "port": port,
            "uploaded": 0,
            "downloaded": 0,
            "left": 1024,
            "compact": 1,
            "numwant": 200,
            "no_peer_id": 1,
        }
    )
    d = bdecode(http_get(url + ("&" if "?" in url else "?") + q, sum(TRACKER_TIMEOUTS)))
    peers = d.get(b"peers", b"")
    if isinstance(peers, list):
        return [(p[b"ip"].decode(), p[b"port"]) for p in peers]
    return [
        (
            socket.inet_ntoa(peers[i : i + 4]),
            struct.unpack(">H", peers[i + 4 : i + 6])[0],
        )
        for i in range(0, len(peers) - 5, 6)
    ]


def announce_udp(url, infohash, peer_id, port):
    u = urllib.parse.urlsplit(url)
    if not u.port:
        raise ValueError(f"no port in {url}")
    family, _, _, _, addr = socket.getaddrinfo(
        u.hostname, u.port, type=socket.SOCK_DGRAM
    )[0]
    with socket.socket(family, socket.SOCK_DGRAM) as s:
        s.connect(addr)

        def call(header, body=b""):  # BEP 15 round trip, retransmitted on loss
            tid = random.getrandbits(32)
            for timeout in TRACKER_TIMEOUTS:
                s.settimeout(timeout)
                s.send(header + struct.pack(">I", tid) + body)
                try:
                    d = s.recv(4096)
                except TimeoutError:
                    continue
                action, rtid = struct.unpack(">II", d[:8])
                if rtid != tid:
                    continue
                if action == 3:
                    raise ConnectionError(d[8:].decode(errors="replace"))
                return d
            raise TimeoutError(f"no answer from {url}")

        conn = struct.unpack(">Q", call(struct.pack(">QI", 0x41727101980, 0))[8:16])[0]
        d = call(
            struct.pack(">QI", conn, 1),
            struct.pack(
                ">20s20sQQQIIIiH",
                infohash,
                peer_id,
                0,
                1024,
                0,
                2,
                0,
                random.getrandbits(32),
                -1,
                port,
            ),
        )
        step = 18 if family == socket.AF_INET6 else 6
        return [
            (
                socket.inet_ntop(family, d[i : i + step - 2]),
                struct.unpack(">H", d[i + step - 2 : i + step])[0],
            )
            for i in range(20, len(d) - step + 1, step)
        ]


# ---------------------------------------------------------------- peers


class Peer:
    def __init__(self, swarm, addr):
        self.swarm, self.addr = swarm, addr
        self.have, self.choked, self.pending = (
            set(),
            True,
            {},
        )  # pending: piece -> request time
        self.writer = None
        self.queue = (
            collections.deque()
        )  # (piece, chunk) assigned but not yet requested
        self.inflight = set()  # (piece, chunk) requested, awaiting data
        self.seen = collections.Counter()  # message ids received, for diagnostics
        self.since = None  # when the handshake completed
        self.closed_with = (
            None  # payload of a CLOSE (0x0d) message, if the peer sent one
        )

    def send(self, msg_id, payload=b""):
        self.writer.write(struct.pack(">IB", len(payload) + 1, msg_id) + payload)

    async def run(self):
        sw = self.swarm
        reader, self.writer = await asyncio.wait_for(
            asyncio.open_connection(*self.addr), CONNECT_TIMEOUT
        )
        try:
            self.writer.write(
                bytes([len(PROTOCOL)])
                + PROTOCOL
                + bytes(8)
                + sw.t.infohash
                + sw.peer_id
            )
            self.send(EXTEND, b"\x00" + sw.handshake)
            self.send(INTERESTED)
            hs = await asyncio.wait_for(reader.readexactly(1 + len(PROTOCOL) + 48), 20)
            if hs[1 : 1 + len(PROTOCOL)] != PROTOCOL or hs[26:46] != sw.t.infohash:
                raise ConnectionError("bad handshake")
            log.info("connected to %s:%d", *self.addr)
            self.since = time.monotonic()
            keepalive = asyncio.create_task(self.keepalive())
            try:
                while True:
                    (n,) = struct.unpack(
                        ">I", await asyncio.wait_for(reader.readexactly(4), 120)
                    )
                    if n > MAX_MESSAGE:
                        raise ConnectionError(f"oversized message ({n} bytes)")
                    if n and self.on_message(await reader.readexactly(n)):
                        sw.schedule()
                    await self.writer.drain()
            finally:
                keepalive.cancel()
        finally:
            self.writer.close()

    async def keepalive(self):
        while True:
            await asyncio.sleep(30)
            self.writer.write(bytes(4))

    def on_message(self, m):
        """Handle one message; returns True when the scheduler should run."""
        k = m[0]
        self.seen[k] += 1
        if k == CLOSE:
            self.closed_with = m[1:300]
            log.info("peer %s:%d sent CLOSE: %r", *self.addr, self.closed_with)
        if k == PIECE:
            idx, _ts, chunk = struct.unpack(">QdH", m[1:19])
            self.inflight.discard((idx, chunk))
            done = self.swarm.got_chunk(self, idx, chunk, m[19:])
            self.pump()
            return done
        if k == HAVE:
            self.have.add(struct.unpack(">Q", m[1:9])[0])
        elif k == LOST:  # never ask for these again
            for i in range(1, len(m) - 7, 8):
                self.have.discard(struct.unpack(">Q", m[i : i + 8])[0])
        elif k == BITFIELD:
            first, count = struct.unpack(">QI", m[1:13])
            if count > len(m[13:]) * 8:
                return False  # malformed: ignore rather than drop the peer
            bits = int.from_bytes(m[13:], "big") >> (len(m[13:]) * 8 - count)
            self.have.update(
                first + i for i in range(count) if bits >> (count - 1 - i) & 1
            )
        elif k == CHOKE:
            self.choked = True
            for idx in list(self.pending):
                self.forget(idx)
        elif k == UNCHOKE:
            self.choked = False
        elif k == PING:  # bandwidth probe, sent every ~10 s
            # the PONG must carry exactly the requested padding (~1-2 s of the stream's
            # bitrate): a short one gets us disconnected. Only absurd sizes are refused.
            _seq, size = struct.unpack(">II", m[1:9])
            log.debug("PING from %s:%d asks for %d bytes", *self.addr, size)
            if size > MAX_PONG:
                raise ConnectionError(f"absurd PING size {size}")
            self.send(PONG, m[1:9] + bytes(size))
            return False
        return k in (HAVE, LOST, BITFIELD, CHOKE, UNCHOKE)

    def request(self, idx):
        """Assign a piece to this peer; its chunks go out as the pipeline drains."""
        self.pending[idx] = time.monotonic()
        self.queue.extend((idx, c) for c in range(self.swarm.t.n_chunks))
        self.pump()

    def pump(self):
        while self.queue and len(self.inflight) < MAX_INFLIGHT:
            req = self.queue.popleft()
            if req[0] in self.pending:
                self.inflight.add(req)
                self.send(REQUEST, struct.pack(">QH", *req))

    def forget(self, idx):
        """Stop expecting a piece from this peer (done elsewhere, timed out, choked)."""
        self.pending.pop(idx, None)
        self.queue = collections.deque(r for r in self.queue if r[0] != idx)
        self.inflight = {r for r in self.inflight if r[0] != idx}


class Swarm:
    def __init__(self, transport, peers, out):
        self.t, self.out = transport, out
        # port we announce (we never listen): fixed per stream so trackers keep one
        # entry for us instead of piling up a new one on every restart
        self.port = 20000 + int.from_bytes(transport.infohash[:2], "big") % 40000
        self.peer_id = (
            b"R30------"
            + "".join(
                random.choices(string.ascii_letters + string.digits, k=11)
            ).encode()
        )
        self.handshake = self.signed_handshake()
        self.known, self.connected, self.failed = (
            set(peers),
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
        self.rounds = 0  # completed tracker rounds
        self.answered = set()  # peers that ever completed a handshake (real ones)

    def signed_handshake(self):
        # extended handshake must carry an ed25519 node_id + signature over sha256(bencoded dict)
        key = ed25519.Ed25519PrivateKey.generate()
        placeholder = bytes(64)
        d = {
            "m": {},
            "p": self.port,
            "v": ENGINE_CODE,
            "pv": 2,
            "platform": 2,
            "nt": 1,
            "signature": placeholder,
            "node_id": key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw),
        }
        raw = bencode(d)
        return raw.replace(
            bencode(placeholder), bencode(key.sign(hashlib.sha256(raw).digest()))
        )

    def got_chunk(self, peer, idx, chunk, data):
        """Store a requested chunk; returns True when it completed a piece."""
        size = min(self.t.chunk_len, self.t.piece_len - chunk * self.t.chunk_len)
        if (
            idx not in peer.pending
            or not 0 <= chunk < self.t.n_chunks
            or len(data) != size
        ):
            return False
        parts = self.chunks.setdefault(idx, {})
        parts[chunk] = data
        if len(parts) < self.t.n_chunks:
            return False
        piece = b"".join(parts[c] for c in range(self.t.n_chunks))
        del self.chunks[idx]
        for p in self.connected.values():
            p.forget(idx)
        if self.t.verify(piece):
            self.done[idx] = piece[: self.t.content_len]
        else:
            log.warning("bad signature on piece %d from %s:%d", idx, *peer.addr)
            peer.have.discard(idx)
        return True

    def schedule(self):
        peers = [p for p in self.connected.values() if p.writer]
        tops = sorted(max(p.have) for p in peers if p.have)
        if not tops:
            return
        # live edge: highest claim that isn't wildly beyond what most peers report
        newest = max(t for t in tops if t <= tops[len(tops) // 2] + OUTLIER)
        behind = int(START_BEHIND * self.t.bitrate / self.t.content_len)
        now = time.monotonic()
        if self.next is None:
            self.next = max(newest - behind, min(min(p.have) for p in peers if p.have))
            self.progress_at = now
            log.info("starting at piece %d (newest %d)", self.next, newest)
        # flush in-order pieces
        while self.next in self.done:
            self.out(self.done.pop(self.next))
            self.next += 1
            self.stall_since, self.progress_at = None, now
            self.emitted_at, self.emitted_any = now, True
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
                if later and now - self.stall_since > STALL_SKIP:
                    log.warning(
                        "piece %d unavailable, skipping to %d", self.next, later[0]
                    )
                    self.next, self.stall_since, self.progress_at = later[0], None, now
            # peers claim to have it but nothing arrives: jump ahead to near the live edge
            else:
                self.stall_since = None
                if now - self.progress_at <= STALL_RESYNC:
                    return self.request_missing(peers, newest, now)
                target = max(self.next + 1, newest - behind)
                log.warning(
                    "stalled %.0fs on piece %d, resyncing at %d",
                    now - self.progress_at,
                    self.next,
                    target,
                )
                self.next, self.progress_at = target, now
        self.request_missing(peers, newest, now)

    def request_missing(self, peers, newest, now):
        for d in (self.chunks, self.done):
            for i in [i for i in d if i < self.next]:
                del d[i]
        for p in peers:
            for i, t0 in list(p.pending.items()):
                if now - t0 > REQUEST_TIMEOUT or i < self.next:
                    p.forget(i)
            for i in [i for i in p.have if i < self.next - 64]:
                p.have.discard(i)
        # request missing pieces in order, each from one unchoked peer that has it
        busy = {i for p in peers for i in p.pending}
        # enough pieces per peer to keep MAX_INFLIGHT chunk requests going, plus one
        per_peer = -(-MAX_INFLIGHT // self.t.n_chunks) + 1
        for i in range(self.next, min(self.next + WINDOW, newest + 1)):
            if i in self.done or i in busy:
                continue
            cands = [
                p
                for p in peers
                if not p.choked and i in p.have and len(p.pending) < per_peer
            ]
            if cands:
                min(cands, key=lambda p: len(p.pending)).request(i)

    async def connect(self, addr):
        peer = self.connected[addr] = Peer(self, addr)
        try:
            await peer.run()
        except Exception as e:  # noqa: BLE001 - a bad peer must never take the client down
            detail = ""
            if (
                peer.since is not None
            ):  # handshake done: say what it sent before leaving
                msgs = ", ".join(f"{k:#04x}x{n}" for k, n in sorted(peer.seen.items()))
                detail = (
                    f" after {time.monotonic() - peer.since:.0f}s connected; "
                    f"choked={peer.choked} pieces={len(peer.have)} msgs=[{msgs}]"
                    + (f" close={peer.closed_with!r}" if peer.closed_with else "")
                )
            log.info("peer %s:%d: %r%s", *addr, e, detail)
            self.failed[addr] = time.monotonic()
        finally:
            del self.connected[addr]
            if peer.since is not None:
                self.answered.add(addr)

    async def announce(self, url):
        fn = announce_udp if url.startswith("udp:") else announce_http
        try:
            peers = await asyncio.to_thread(
                fn, url, self.t.infohash, self.peer_id, self.port
            )
            log.info("%s: %d peers", url, len(peers))
            # trackers hand us back our own entry: same port, our public IP
            self.known.update(a for a in peers if a[1] != self.port)
        except Exception as e:  # noqa: BLE001 - a dead tracker is not fatal
            log.info("%s: %r", url, e)

    async def trackers(self):
        while True:
            # all trackers at once: a dead one (~18 s of UDP retries) delays nobody
            await asyncio.gather(*(self.announce(u) for u in self.t.trackers))
            self.rounds += 1
            await asyncio.sleep(60 if self.connected else 15)

    async def run(self):
        tasks = {asyncio.create_task(self.trackers())}
        while True:
            now = time.monotonic()
            idle = [
                a
                for a in self.known - set(self.connected)
                if now - self.failed.get(a, -1e9) > 30
            ]
            established = sum(p.since is not None for p in self.connected.values())
            slots = min(
                MAX_PEERS - established,
                MAX_CONNECTING - (len(self.connected) - established),
            )
            for addr in idle[: max(0, slots)]:
                tasks.add(asyncio.create_task(self.connect(addr)))
            try:
                self.schedule()
            except Exception:
                log.exception("scheduler error")
            dead = None
            if not self.emitted_any and now - self.opened_at > START_DEADLINE:
                # peers but no video (choked, or nothing to give): fail fast so the
                # viewer gets a 503 and can try another stream
                dead = (
                    f"no video within {START_DEADLINE:.0f}s of opening "
                    f"({len(self.connected)} peers, "
                    f"{sum(not p.choked for p in self.connected.values())} unchoked, "
                    f"{len(self.known)} known)"
                )
            elif now - self.emitted_at > DEAD_AFTER:
                dead = (
                    f"no video for {DEAD_AFTER:.0f}s ({len(self.connected)} peers, "
                    f"{sum(not p.choked for p in self.connected.values())} unchoked, "
                    f"{len(self.known)} known)"
                )
            elif (
                self.rounds >= NO_PEERS_ROUNDS
                and not self.answered
                and not self.connected
                and all(a in self.failed for a in self.known)
            ):
                # every announced peer was tried and none even answered the handshake:
                # only us (or stale/fake tracker entries) out there
                dead = (
                    f"no reachable peer after {self.rounds} tracker rounds "
                    f"({len(self.known)} announced, none answered)"
                )
            if dead:
                for t in tasks:
                    t.cancel()
                raise ChannelDead(dead)
            tasks = {t for t in tasks if not t.done()}
            try:
                await asyncio.sleep(1)
            except asyncio.CancelledError:
                for t in tasks:
                    t.cancel()
                raise


# ---------------------------------------------------------------- output


class Output:
    """Fan-out of the stream to consumers; each one starts on an MPEG-TS packet boundary."""

    def __init__(self):
        self.queues = set()

    def __call__(self, data):
        for q in list(self.queues):
            if q.full():  # consumer stopped reading: cut it loose, don't buffer forever
                self.drop(q)
            else:
                q.put_nowait(data)

    def drop(self, q):
        self.queues.discard(q)
        while not q.empty():
            q.get_nowait()
        q.put_nowait(None)

    def close(self):  # stream is over: disconnect every consumer
        for q in list(self.queues):
            self.drop(q)

    async def consume(self, send):
        q = asyncio.Queue(OUTPUT_BACKLOG)
        self.queues.add(q)

        async def get():
            data = await q.get()
            if data is None:
                raise ConnectionError("dropped (too slow or stream ended)")
            return data

        try:
            buf = b""
            while True:
                buf += await get()
                sync = next(
                    (
                        i
                        for i in range(len(buf) - 376)
                        if buf[i] == buf[i + 188] == buf[i + 376] == 0x47
                    ),
                    None,
                )
                if sync is not None:
                    break
                if len(buf) > 1 << 22:
                    raise ValueError("no MPEG-TS sync in stream")
            await send(buf[sync:])
            while True:
                await send(await get())
        finally:
            self.queues.discard(q)


class Channel:
    """One live stream being downloaded, shared by all its viewers."""

    def __init__(self, t, peers=()):
        self.t, self.out = t, Output()
        log.warning(
            "%s  content_id=%s infohash=%s piece=%d bitrate=%d trackers=%s",
            t.name,
            t.content_id,
            t.infohash.hex(),
            t.piece_len,
            t.bitrate,
            t.trackers,
        )
        self.task = asyncio.create_task(Swarm(t, peers, self.out).run())
        self.task.add_done_callback(self.ended)

    def ended(self, task):
        if not task.cancelled():
            log.warning("channel %s ended: %s", self.t.content_id, task.exception())
        self.out.close()

    @classmethod
    async def open(cls, source, peers=(), require_listed=False):
        t = await asyncio.to_thread(load_source, source)
        if require_listed:
            index = await asyncio.to_thread(live_index)
            if index is not None and t.infohash.hex() not in index:
                raise ChannelDead(
                    f"{t.name.strip()}: not in Ace's index of live channels"
                )
        return cls(t, peers)


IDLE_CLOSE = 30  # seconds a channel keeps downloading after its last viewer leaves


async def serve_http(
    port, fixed=None, peers=(), host="127.0.0.1", require_listed=False
):
    """With a fixed channel any path plays it; otherwise mimics the engine: /ace/getstream?id=<content_id>."""
    channels = {}  # content_id -> task resolving to a Channel
    reapers = set()  # keeps close_if_idle tasks alive until they run

    async def close_if_idle(cid):
        await asyncio.sleep(IDLE_CLOSE)
        task = channels.get(cid)
        if (
            task
            and task.done()
            and not task.exception()
            and not task.result().out.queues
        ):
            log.warning("closing idle channel %s", cid)
            task.result().task.cancel()
            del channels[cid]

    async def handle(reader, writer):
        async def send(data):
            writer.write(data)
            await writer.drain()

        cid = None
        host_, port_ = writer.get_extra_info("peername")[:2]
        client = f"{host_}:{port_}"
        t0 = time.monotonic()
        sent = 0
        outcome = "error"
        try:
            request = (await reader.readuntil(b"\r\n\r\n")).decode(errors="replace")
            method, target = request.split()[:2]
            log.info("%s %s %s", client, method, target)
            if fixed:
                chan = fixed
            else:
                url = urllib.parse.urlsplit(target)
                q = urllib.parse.parse_qs(url.query)
                cid = (q.get("id") or q.get("content_id") or [None])[0] or next(
                    iter(re.findall(r"[0-9a-fA-F]{40}", url.path)), None
                )
                if not cid:
                    return await send(
                        b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n"
                    )
                cid = cid.lower()
                old = channels.get(cid)
                if (
                    old is None
                    or (old.done() and old.exception())
                    or (old.done() and old.result().task.done())  # died: start over
                ):
                    channels[cid] = asyncio.create_task(
                        Channel.open(cid, peers, require_listed)
                    )
                try:
                    chan = await asyncio.shield(channels[cid])
                except Exception as e:  # noqa: BLE001 - reported to the HTTP client
                    log.warning("cannot open %s: %s", cid, e)
                    outcome = f"cannot open: {e}"
                    status = (
                        b"503 Service Unavailable"
                        if isinstance(e, ChannelDead)
                        else b"502 Bad Gateway"
                    )
                    return await send(
                        b"HTTP/1.1 " + status + b"\r\nContent-Length: 0\r\n\r\n"
                    )
            ok = b"HTTP/1.1 200 OK\r\nContent-Type: video/mp2t\r\nConnection: close\r\n\r\n"
            if method == "HEAD":
                outcome = "HEAD"
                return await send(ok)
            # the 200 goes out with the first video, so a channel that dies before
            # producing any gets a 503 and players/Dispatcharr can fail over at once
            answered = False

            async def send_video(data):
                nonlocal answered, sent
                if not answered:
                    answered = True
                    log.info("%s: 200 after %.1fs", client, time.monotonic() - t0)
                    await send(ok)
                await send(data)
                sent += len(data)

            # stop as soon as the client hangs up, even if no data is flowing
            # (a stalled channel never writes, so a dead socket would go unnoticed)
            async def hung_up():
                while await reader.read(1 << 16):
                    pass

            tasks = [
                asyncio.create_task(chan.out.consume(send_video)),
                asyncio.create_task(hung_up()),
            ]
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for t in tasks:
                    t.cancel()
            outcome = "client hung up" if tasks[1] in done else "stream ended"
            if not answered:  # channel died before any video
                if tasks[1] not in done:
                    outcome = "503, no video"
                return await send(
                    b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\n\r\n"
                )
            for t in done:
                t.result()
        except (
            ConnectionError,
            OSError,
            ValueError,
            asyncio.IncompleteReadError,
            asyncio.LimitOverrunError,
        ) as e:
            outcome = f"{outcome} ({e!r})"
        finally:
            writer.close()
            log.info(
                "%s: done after %.1fs, %d bytes sent: %s",
                client,
                time.monotonic() - t0,
                sent,
                outcome,
            )
            if cid:
                task = asyncio.create_task(close_if_idle(cid))
                reapers.add(task)
                task.add_done_callback(reapers.discard)

    server = await asyncio.start_server(handle, host, port)
    log.warning(
        "serving on http://%s:%d/%s",
        host,
        port,
        "" if fixed else "ace/getstream?id=<content_id>",
    )
    await server.serve_forever()


def check(sources):
    """Print whether each channel is in Ace's index of live channels."""
    index = live_index()
    for src in sources:
        try:
            t = load_source(src)
        except Exception as e:  # noqa: BLE001 - report and go on with the next one
            print(f"{src}  cannot resolve: {e}")
            continue
        entry = (index or {}).get(t.infohash.hex())
        if index is None:
            state = "index unavailable"
        elif entry:
            age = (time.time() - entry[1]) / 60
            state = f"LISTED availability={entry[0]:.2f} (updated {age:.0f} min ago)"
        else:
            state = "NOT LISTED"
        print(f"{t.content_id}  {state}  {t.name.strip()}")


async def main_async(args):
    peers = [(h, int(p)) for h, p in (x.rsplit(":", 1) for x in args.peer)]
    chan = await Channel.open(args.source, peers) if args.source else None
    if args.http:
        await serve_http(args.http, chan, peers, args.bind, args.require_listed)
        return
    to_file = args.output != "-"
    f = (
        await asyncio.to_thread(open, args.output, "wb")
        if to_file
        else sys.stdout.buffer
    )

    def write(data):
        f.write(data)
        f.flush()

    try:
        await asyncio.gather(
            chan.task, chan.out.consume(lambda data: asyncio.to_thread(write, data))
        )
    finally:
        if to_file:
            f.close()


def main():
    ap = argparse.ArgumentParser(
        prog="aceclient",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument(
        "source",
        nargs="?",
        help="content id, acestream://id, .acelive path or URL "
        "(omit with --http to serve any channel via /ace/getstream?id=...)",
    )
    ap.add_argument("-o", "--output", default="-", help="output file (default: stdout)")
    ap.add_argument(
        "--http", type=int, metavar="PORT", help="serve the stream over HTTP instead"
    )
    ap.add_argument(
        "--bind",
        default="127.0.0.1",
        metavar="ADDR",
        help="address for --http (default 127.0.0.1; 0.0.0.0 to allow LAN/Docker)",
    )
    ap.add_argument(
        "--peer",
        action="append",
        default=[],
        metavar="HOST:PORT",
        help="extra peer to connect to",
    )
    ap.add_argument(
        "--require-listed",
        action="store_true",
        help="with --http: answer 503 at once for channels missing from Ace's index "
        "of live channels (unpublished channels are refused too)",
    )
    ap.add_argument(
        "--check",
        nargs="+",
        metavar="ID",
        help="just report whether these channels are in Ace's index of live channels",
    )
    ap.add_argument("-v", "--verbose", action="count", default=0)
    args = ap.parse_args()
    if args.check:
        logging.basicConfig(level=logging.WARNING, format="%(message)s")
        return check(args.check)
    if not args.source and not args.http:
        ap.error("a source is required unless --http is given")
    if args.source and not (
        re.fullmatch(r"(acestream://)?[0-9a-fA-F]{40}", args.source)
        or args.source.startswith(("http://", "https://"))
        or os.path.isfile(args.source)
    ):
        ap.error(
            f"source {args.source!r} is not a content id, URL or .acelive file "
            "(note: -v takes no value, repeat it instead: -v / -vv)"
        )
    logging.basicConfig(
        level=[logging.WARNING, logging.INFO, logging.DEBUG][min(args.verbose, 2)],
        format="%(asctime)s %(message)s",
        stream=sys.stderr,
    )
    with contextlib.suppress(KeyboardInterrupt, BrokenPipeError):
        try:
            asyncio.run(main_async(args))
        except ChannelDead:
            sys.exit(1)  # already logged by Channel.ended


if __name__ == "__main__":
    main()
