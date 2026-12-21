"""Transport files (.acelive) and resolving a content id into one."""

import base64
import contextlib
import hashlib
import logging
import math
import os
import random
import re
import threading
import time
import urllib.error
import urllib.parse
import xml.etree.ElementTree as ET

from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.serialization import load_der_public_key

from . import collect
from .bencode import bdecode, bencode
from .config import state_path, write_atomic
from .net import http_get

log = logging.getLogger("ace")

ENGINE_VERSION, ENGINE_CODE = "3.2.11", 3021100

# transport file (.acelive): b'AceStreamTransport\x00\x02' + AES-128-CBC(bencoded dict), fixed key/iv
TRANSPORT_MAGIC = b"AceStreamTransport\x00\x02"
TRANSPORT_KEY = bytes.fromhex("a50c4e33a2f48cc50ce275c9ff3a31bf")
TRANSPORT_IV = bytes.fromhex("74e9cdd6391bcbd565f99503313329a3")
# infohash = sha1(bencode([[k, v], ...])) over these keys, in this order, when present;
# any other key (trackers, permanent, quality, categories...) is left out. Checked
# against the engine's own code and its results (docs/protocolo.md, "Transport file").
# The engine's list also has tns, but a tns key in the file doesn't change its result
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
    b"provider_sid",
    b"access",
    b"sharing",
    b"private",
    b"license",
)

MAX_CHUNKS = 1024  # chunks in a piece at most
MAX_CHUNK_LEN = 1 << 21  # a single PIECE message can't exceed peer.MAX_MESSAGE
MAX_PIECE_LEN = 16 << 20  # real live pieces are 512 KB - 4 MB; never a 2 GB bomb
MIN_RSA_BITS, MAX_RSA_BITS = 512, 4096  # huge keys would stall verification on the loop
MAX_TRANSPORT_BYTES = 1 << 20  # an .acelive file is a few KB
MAX_TRANSPORTS = 2048  # in-memory cache cap (disk copies remain in state_path)
# trackers taken from a file, all announced to every minute: a made-up file with
# thousands, all aimed at one host, would turn every client into a flood. Real
# ones list a few (up to 50 seen)
MAX_TRACKERS = 64
CID_RE = re.compile(r"[0-9a-fA-F]{40}")

# content_id -> transport file: GET http://sN.torrentstream.*/gettorrent, request and response are
# "signed" with sha1(payload + fixed secret)
RESOLVE_HOSTS = [
    f"s{n}.torrentstream.{tld}" for n in (1, 2, 3) for tld in ("info", "net", "org")
]
REQUEST_SECRET = b"H!+:H1NnvvX\\x0bS'(;0/A\\nR{${\\n/3%1\\x0b*[r0o>QzNGKkXT@v\\x0b3DN;gx_66L2 {`F0,\\tKm>XoG~iY(\\x0bu]6E}\\t~07&H;9qE1d?d-A7S("
RESPONSE_SECRET = b'CNVU\\\\w5S/HGg"pSzY&O"`uGCD18\\x0cfS|h2H4eJBihWumSD7zSv;8,=z2?<\\tl6ka\\n\\x0c*O<3dzOZ|MT11]f0 Xuc| R"$D;SsYm\\rw*..8h7d4k'


class Transport:
    def __init__(self, raw):
        # any malformed file is a ValueError: callers take that as "not a usable
        # stream", not as the servers failing (which pauses all resolving)
        try:
            self.parse(raw)
        except (
            KeyError,
            TypeError,
            IndexError,
            AttributeError,
            UnsupportedAlgorithm,
        ) as e:
            raise ValueError(f"malformed transport file: {e!r}") from e

    def parse(self, raw):
        if not raw.startswith(TRANSPORT_MAGIC):
            raise ValueError("not an AceStreamTransport v2 file")
        dec = Cipher(algorithms.AES(TRANSPORT_KEY), modes.CBC(TRANSPORT_IV)).decryptor()
        plain = dec.update(raw[len(TRANSPORT_MAGIC) :]) + dec.finalize()
        m = bdecode(plain[: -plain[-1]])
        self.content_id = hashlib.sha1(raw).hexdigest()
        self.raw = raw  # kept for a recording of the channel (record.py)
        self.infohash = hashlib.sha1(
            bencode([[k, m[k]] for k in INFOHASH_KEYS if k in m])
        ).digest()
        self.name = m.get(b"name", b"").decode(errors="replace")
        if b"piece_length" not in m:
            raise ValueError(f"{self.name.strip()!r} is not a live stream (VOD/file?)")
        self.piece_len, self.chunk_len, self.bitrate = (
            m[b"piece_length"],
            m[b"chunk_length"],
            m[b"bitrate"],
        )
        if min(self.piece_len, self.chunk_len, self.bitrate) <= 0:
            raise ValueError(f"{self.name.strip()!r}: nonsensical stream parameters")
        # entries may be lists (announce-list style) or several urls separated by spaces
        self.trackers = list(  # dedupe, keeping order: files often repeat trackers
            dict.fromkeys(
                u
                for t in m.get(b"trackers", [])
                for x in (t if isinstance(t, list) else [t])
                for u in x.decode().split()
            )
        )[:MAX_TRACKERS]
        self.pubkey, self.sig_len = None, 0
        if m.get(b"authmethod") == b"RSA":
            self.pubkey = load_der_public_key(m[b"pubkey"])
            # another kind of key (EC, say) would fail every piece's check with a
            # TypeError, hanging up on every peer that delivers one
            if not isinstance(self.pubkey, rsa.RSAPublicKey):
                raise ValueError(
                    f"authmethod RSA, but not an RSA key: {type(self.pubkey)}"
                )
            if not MIN_RSA_BITS <= self.pubkey.key_size <= MAX_RSA_BITS:
                raise ValueError(f"unsupported RSA key size {self.pubkey.key_size}")
            self.sig_len = self.pubkey.key_size // 8
        elif m.get(b"authmethod") not in (None, b"None"):
            raise ValueError(f"unsupported authmethod {m.get(b'authmethod')!r}")
        self.content_len = self.piece_len - self.sig_len  # piece = content + signature
        self.n_chunks = -(-self.piece_len // self.chunk_len)
        # every piece is asked for chunk by chunk: a made-up file must not have
        # millions of them (real ones have 64 or fewer) or absurdly huge chunks/pieces
        if (
            self.content_len <= 0
            or self.piece_len > MAX_PIECE_LEN
            or self.n_chunks > MAX_CHUNKS
            or self.chunk_len > MAX_CHUNK_LEN
        ):
            raise ValueError(f"{self.name.strip()!r}: nonsensical piece size")

    @property
    def declared_pace(self):
        return self.content_len / self.bitrate

    def all_trackers(self, extra=()):
        return list(dict.fromkeys([*self.trackers, *extra]))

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


class UnknownContentId(RuntimeError):
    """The servers answered, and none of them knows this id."""


class ResolveFailed(RuntimeError):
    """No server gave a usable answer. retry_after: the longest wait a server asked
    for (429/503 with Retry-After, in seconds), or None if none did."""

    def __init__(self, msg, retry_after=None):
        super().__init__(msg)
        self.retry_after = retry_after


def retry_after(e):
    """Seconds a server asked us to wait before asking again, or None."""
    if not isinstance(e, urllib.error.HTTPError) or e.code not in (429, 503):
        return None
    try:
        secs = float(e.headers.get("Retry-After", ""))
    except ValueError:  # absent, or an HTTP date: no usable number
        return None
    return max(0.0, secs) if math.isfinite(secs) else None


_first_host = 0  # index in RESOLVE_HOSTS of the last responsive mirror


def resolve_content_id(cid):
    global _first_host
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
    unknown = 0  # servers that answered with nothing: they don't know the id
    failed = 0  # servers we got no usable answer from (down, timeout, bad reply)
    wait = None  # the longest Retry-After any of them sent
    start_idx = _first_host
    n_hosts = len(RESOLVE_HOSTS)
    for offset in range(n_hosts):
        idx = (start_idx + offset) % n_hosts
        host = RESOLVE_HOSTS[idx]
        text, start = "", time.monotonic()
        try:
            text = http_get(
                f"http://{host}/gettorrent?{urllib.parse.urlencode(q)}"
            ).decode(errors="replace")
            if not text.strip():
                collect.resolve(
                    cid, host, time.monotonic() - start, None, None, "unknown"
                )
                _first_host = idx
                unknown += 1
                if unknown >= 2:  # the hosts are mirrors: the rest won't know it either
                    break
                continue
            sig = re.search(r' sig="([0-9a-f]{40})"', text)
            body = text.replace(sig.group(0), "", 1) if sig else text
            root = ET.fromstring(body)
            # trust the file if the server's MAC + our nonce check out, or if it hashes
            # to the id. The <checksum> element is no proof: it's the sha1 of the file
            # (not the id), and it comes in the same unauthenticated reply. Neither is
            # the MAC against someone on the path: its key ships with every engine.
            # The servers offer no working HTTPS (expired certificates, and a 404
            # for /gettorrent even without checking them).
            signed = (
                bool(sig)
                and root.get("r") == r
                and hashlib.sha1(body.encode() + RESPONSE_SECRET).hexdigest()
                == sig.group(1)
            )
            raw = base64.b64decode(root.findtext("torrent") or "")
            if not (signed or hashlib.sha1(raw).hexdigest() == cid):
                raise ValueError(
                    f"unverified response (sha1={hashlib.sha1(raw).hexdigest()})"
                )
        except Exception as e:  # noqa: BLE001 - any failure: try the next host
            failed += 1
            w = retry_after(e)
            status = e.code if isinstance(e, urllib.error.HTTPError) else None
            collect.resolve(cid, host, time.monotonic() - start, status, w, repr(e))
            if w is not None:
                wait = max(wait or 0.0, w)
            # unknown ids get an empty answer from every host: keep that out of the
            # default log, the final error says it once
            log.debug(
                "resolve via %s failed: %r; response tail: %r", host, e, text[-300:]
            )
            continue
        # a genuine answer: if it isn't a usable live stream, no other host will
        # say otherwise
        _first_host = idx
        collect.resolve(cid, host, time.monotonic() - start, None, None, "ok")
        Transport(raw)
        return raw
    if unknown >= 2 or (unknown and not failed):
        raise UnknownContentId(f"cannot resolve content id {cid} (no server knows it)")
    raise ResolveFailed(
        f"cannot resolve content id {cid} ({failed} servers failed, "
        f"{unknown} don't know it"
        + (f", asked to wait {wait:.0f}s" if wait is not None else "")
        + ")",
        wait,
    )


_transports = {}  # content id -> transport file, as resolved (bounded)
_transports_lock = threading.Lock()


def _read_transport_file(path):
    with open(path, "rb") as f:
        raw = f.read(MAX_TRANSPORT_BYTES + 1)
    if len(raw) > MAX_TRANSPORT_BYTES:
        raise ValueError(f"transport file over {MAX_TRANSPORT_BYTES} bytes")
    return raw


def transport_for(cid):
    """The transport file of a content id: resolved once, then kept (in memory and
    in the state directory). A content id names one published file, so the
    answer never changes; asking again only costs time on every channel open."""
    with _transports_lock:
        if (raw := _transports.get(cid)) is not None:
            return raw
    path = state_path(f"transports/{cid}.acelive")
    if path:
        with contextlib.suppress(OSError, ValueError):
            raw = _read_transport_file(path)
        if raw is not None:
            try:
                Transport(raw)
            except ValueError:
                raw = None  # damaged copy: resolve it again
    if raw is None:
        raw = resolve_content_id(cid)
        if path:
            try:
                write_atomic(path, raw)
            except OSError as e:
                log.warning("can't keep the transport file of %s: %r", cid, e)
    with _transports_lock:
        _transports[cid] = raw
        while len(_transports) > MAX_TRANSPORTS:
            del _transports[next(iter(_transports))]
    return raw


def have_transport(cid):
    """Whether the transport file of this id is already kept (no request needed)."""
    with _transports_lock:
        if cid in _transports:
            return True
    path = state_path(f"transports/{cid}.acelive")
    return bool(path and os.path.exists(path))


def content_id(src):
    """The content id in src (bare or acestream://), lowercased; None if it's not one."""
    src = src.removeprefix("acestream://")
    return src.lower() if CID_RE.fullmatch(src) else None


def load_source(src):
    if cid := content_id(src):
        t = Transport(transport_for(cid))
        t.content_id = cid  # the id names the published file, not this copy of it
        return t
    if src.startswith(("http://", "https://")):
        return Transport(http_get(src))
    return Transport(_read_transport_file(src))
