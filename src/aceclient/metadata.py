"""Resolve an Ace Stream infohash to its Transport (.acelive) over P2P (ut_metadata).

Peers with nt=1 (clients) and nt=2 (emitters) answer an EXTEND ut_metadata
request {msg_type: 0, version: 1, full: 1} with {msg_type: 1, full: 1,
total_size: N} + raw .acelive bytes. Support nodes (nt=3, node.so) advertise
ut_metadata in EXTEND but close the connection on any request, so we skip them.

Every received transport is verified cryptographically: Transport(data).infohash
must match the requested infohash (the infohash commits to pubkey, authmethod,
piece_length, chunk_length, bitrate, name, etc.). Verified transports are kept
in transports/ih-<infohash>.acelive so later opens need no P2P lookup.
"""

import asyncio
import contextlib
import hashlib
import logging
import os
import re
import socket
import struct
import threading
import time

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from .bencode import bdecode_prefix, bencode
from .config import cfg, state_path, write_atomic
from .listen import listener, pending_metadata
from .net import source
from .resolver import resolver
from .trackers import announce, announce_async
from .transport import CID_RE, ENGINE_CODE, MAX_TRACKERS, ResolveFailed, Transport
from .wire import EXTEND, HANDSHAKE_LEN, HEADER_LEN, PROTOCOL, decode_extend

log = logging.getLogger("ace")

# Trackers that together covered 100% of 501 infohashes in collect.sqlite, plus
# the torrentstream mirrors and torrent.eu.org for redundancy.
BOOTSTRAP_TRACKERS = (
    "udp://t1.torrentstream.org:2710/announce",
    "udp://t2.torrentstream.org:2710/announce",
    "udp://t3.torrentstream.org:2710/announce",
    "udp://open.stealth.si:80/announce",
    "udp://tracker.opentrackr.org:1337/announce",
    "udp://tracker.torrent.eu.org:451/announce",
)

INFOHASH_PREFIX = re.compile(
    r"^(?:infohash:|acestream:\?infohash=)([0-9a-fA-F]{40})$", re.IGNORECASE
)
MAX_METADATA_BYTES = 256 << 10  # real .acelive files are 400-2000 B
MAX_MSG_BYTES = 512 << 10
MAX_CONCURRENT = 20
MAX_PEERS = 60
PEER_TIMEOUT = 5.0
UT_METADATA_LOCAL_ID = 2
MAX_IH_TRANSPORTS = 1024  # cap on infohash -> raw .acelive kept in RAM

_default_announce = announce
_lock = threading.Lock()
_ih_transports = {}  # infohash hex -> raw .acelive bytes (bounded)


def _cache_ih_transport(ih_hex, raw):
    with _lock:
        _ih_transports.pop(ih_hex, None)
        _ih_transports[ih_hex] = raw
        while len(_ih_transports) > MAX_IH_TRANSPORTS:
            del _ih_transports[next(iter(_ih_transports))]


def valid_infohash(value):
    """40-hex infohash (lowercased), or None."""
    return value.lower() if value and CID_RE.fullmatch(value) else None


def infohash_of(src):
    """40-hex infohash from 'infohash:<hex>' or 'acestream:?infohash=<hex>', or None."""
    if not src:
        return None
    m = INFOHASH_PREFIX.fullmatch(src.strip())
    return m.group(1).lower() if m else None


def _ih_cache_path(ih_hex):
    return state_path(f"transports/ih-{ih_hex}.acelive")


def cached_transport_for_infohash(ih_hex):
    """Return raw .acelive bytes for `ih_hex` from memory/disk cache, or None."""
    with _lock:
        if (raw := _ih_transports.get(ih_hex)) is not None:
            return raw
    if path := _ih_cache_path(ih_hex):
        try:
            with open(path, "rb") as f:
                raw = f.read(MAX_METADATA_BYTES + 1)
            if len(raw) <= MAX_METADATA_BYTES:
                t = Transport(raw)
                if t.infohash.hex() == ih_hex:
                    _cache_ih_transport(ih_hex, raw)
                    return raw
        except (OSError, ValueError):
            pass
    if raw := resolver.transport_for_infohash(ih_hex):
        _cache_ih_transport(ih_hex, raw)
        return raw
    return None


def _save_transport(ih_hex, raw):
    _cache_ih_transport(ih_hex, raw)
    if path := _ih_cache_path(ih_hex):
        try:
            write_atomic(path, raw)
        except OSError as e:
            log.warning("can't keep the transport file for infohash %s: %r", ih_hex, e)


def _signed_extend(node_key, peer_ip):
    """Minimal signed Ace EXTEND handshake advertising ut_metadata."""
    placeholder = bytes(64)
    d = {
        "ace_metadata_version": 1,
        "lsp": 1,
        "m": {"ut_metadata": UT_METADATA_LOCAL_ID},
        "mi": {
            "is_accessible": int(listener.port is not None),
            "down_rate": 0,
            "up_rate": 0,
            "top_up_rate": 0,
            "top_session_up_rate": 0,
            "upload_rating": 0,
            "live_window_size": 823,
        },
        "node_id": node_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw),
        "nt": 1,
        "p": listener.port or 8621,
        "platform": 2,
        "pv": 2,
        "signature": placeholder,
        "stream_statuses": {},
        "ts": 0,
        "tt": "bt",
        "v": ENGINE_CODE,
    }
    for family in (socket.AF_INET, socket.AF_INET6):
        try:
            d["yourip"] = socket.inet_pton(family, peer_ip)
            break
        except OSError:
            pass
    raw = bencode(d)
    sig = node_key.sign(hashlib.sha256(raw).digest())
    return raw.replace(bencode(placeholder), bencode(sig), 1)


def parse_ut_metadata_reply(payload, expected_infohash):
    """Parse an EXTEND ut_metadata reply body (after the 0x14 + sub-id bytes).

    Returns (Transport, raw_bytes) if valid and matching expected_infohash,
    else None.
    """
    if not payload or len(payload) > MAX_METADATA_BYTES + 256:
        return None
    try:
        hdr, pos = bdecode_prefix(payload)
    except ValueError:
        return None
    if not isinstance(hdr, dict) or hdr.get(b"msg_type") != 1 or hdr.get(b"full") != 1:
        return None
    data = payload[pos:]
    if not data or len(data) > MAX_METADATA_BYTES:
        return None
    total = hdr.get(b"total_size")
    if isinstance(total, int) and total != len(data):
        return None
    try:
        t = Transport(data)
    except ValueError:
        return None
    if t.infohash != expected_infohash:
        return None
    return t, data


async def _exchange_metadata(
    reader,
    writer,
    peer_ip,
    ih_bytes,
    node_key,
    peer_id,
    *,
    incoming_hs=None,
    limit=PEER_TIMEOUT,
):
    """Run handshake (or finish incoming handshake) + ut_metadata on one peer."""
    try:
        async with asyncio.timeout(limit):
            hs = bytes([len(PROTOCOL)]) + PROTOCOL + bytes(8) + ih_bytes + peer_id
            writer.write(hs)
            ext = b"\x00" + _signed_extend(node_key, peer_ip)
            writer.write(struct.pack(">IB", 1 + len(ext), EXTEND) + ext)
            await writer.drain()

            if incoming_hs is None:
                peer_hs = await reader.readexactly(HANDSHAKE_LEN)
                if peer_hs[1 : 1 + len(PROTOCOL)] != PROTOCOL:
                    return None
                if peer_hs[1 + len(PROTOCOL) + 8 : HEADER_LEN] != ih_bytes:
                    return None
            else:
                # listen.py already read HEADER_LEN; read the peer's 20-byte peer_id
                await reader.readexactly(20)

            asked = False
            while True:
                hdr = await reader.readexactly(4)
                (length,) = struct.unpack(">I", hdr)
                if length == 0:
                    continue
                if length > MAX_MSG_BYTES:
                    return None
                msg = await reader.readexactly(length)
                if msg[0] != EXTEND or len(msg) <= 2:
                    continue
                if msg[1] == 0 and not asked:
                    d = decode_extend(msg)
                    if not d:
                        continue
                    if d.get(b"nt") == 3:
                        # Support nodes (node.so) advertise ut_metadata but drop the
                        # connection upon receiving any request.
                        return None
                    ut_id = (d.get(b"m") or {}).get(b"ut_metadata")
                    amv = d.get(b"ace_metadata_version", 0)
                    if (
                        isinstance(ut_id, int)
                        and 0 < ut_id < 256
                        and isinstance(amv, int)
                        and amv >= 1
                    ):
                        req = bencode({b"msg_type": 0, b"version": 1, b"full": 1})
                        body = bytes([ut_id]) + req
                        writer.write(struct.pack(">IB", 1 + len(body), EXTEND) + body)
                        await writer.drain()
                        asked = True
                elif msg[1] == UT_METADATA_LOCAL_ID:
                    if res := parse_ut_metadata_reply(msg[2:], ih_bytes):
                        return res
                    return None
    except (OSError, TimeoutError, asyncio.IncompleteReadError):
        return None
    finally:
        writer.close()
    return None


class NoPeerHasIt(ResolveFailed):
    """Trackers answered (or peers were reached), but none gave the transport:
    the channel has no peers, as a dead one, not a network failure."""

    trackers = (0, 0, 0)  # trackers that answered, trackers asked, peers they listed


def _attach_fallback_trackers(t):
    """Keep the transport's own trackers first, adding bootstrap trackers as
    fallback (up to MAX_TRACKERS) in case a hostile peer stripped trackers."""
    merged = list(dict.fromkeys([*t.trackers, *BOOTSTRAP_TRACKERS]))[:MAX_TRACKERS]
    t.trackers = merged
    return t


async def resolve_infohash(ih_hex, extra_peers=(), deadline=None):
    """Resolve a 40-hex infohash to a verified Transport (cache first, else P2P ut_metadata)."""
    ih_hex = valid_infohash(ih_hex)
    if not ih_hex:
        raise ValueError("not an infohash")
    if raw := await asyncio.to_thread(cached_transport_for_infohash, ih_hex):
        return _attach_fallback_trackers(Transport(raw))

    ih_bytes = bytes.fromhex(ih_hex)
    node_key = Ed25519PrivateKey.generate()
    peer_id = b"R30------" + os.urandom(11)
    port = listener.port or 8621
    timeout = deadline if deadline is not None else min(cfg.stream.start_deadline, 15.0)
    end_at = time.monotonic() + max(2.0, timeout)

    found = asyncio.Event()
    result = []
    incoming_tasks = set()

    def on_incoming(reader, writer, addr, hs):
        if found.is_set() or len(incoming_tasks) >= MAX_CONCURRENT:
            writer.close()
            return

        async def handle():
            rem = max(0.5, min(PEER_TIMEOUT, end_at - time.monotonic()))
            res = await _exchange_metadata(
                reader,
                writer,
                addr[0],
                ih_bytes,
                node_key,
                peer_id,
                incoming_hs=hs,
                limit=rem,
            )
            if res and not found.is_set():
                result.append(res)
                found.set()

        task = asyncio.create_task(handle())
        incoming_tasks.add(task)
        task.add_done_callback(incoming_tasks.discard)

    pending_metadata[ih_bytes] = on_incoming
    sem = asyncio.Semaphore(MAX_CONCURRENT)
    tried = set()
    peer_tasks = set()

    def dial(host, p):
        if found.is_set() or (host, p) in tried or len(tried) >= MAX_PEERS:
            return
        if listener.is_us((host, p)):
            return
        tried.add((host, p))

        async def run_one():
            async with sem:
                if found.is_set():
                    return
                rem = end_at - time.monotonic()
                if rem <= 0.2:
                    return
                step = min(PEER_TIMEOUT, rem)
                via = source() if cfg.vpn.peers else None
                try:
                    reader, writer = await asyncio.wait_for(
                        asyncio.open_connection(host, p, local_addr=via), timeout=step
                    )
                except (OSError, TimeoutError):
                    return
                res = await _exchange_metadata(
                    reader, writer, host, ih_bytes, node_key, peer_id, limit=step
                )
                if res and not found.is_set():
                    result.append(res)
                    found.set()

        task = asyncio.create_task(run_one())
        peer_tasks.add(task)
        task.add_done_callback(peer_tasks.discard)

    for host, p in extra_peers:
        dial(host, p)

    trackers = list(dict.fromkeys([*BOOTSTRAP_TRACKERS, *cfg.trackers.extra]))

    answered, listed = [], set()  # trackers that replied, even with no peers; theirs

    async def ask_tracker(url):
        try:
            if url.startswith("udp:") and announce is _default_announce:
                peers = await announce_async(url, ih_bytes, peer_id, port)
            else:
                peers = await asyncio.to_thread(announce, url, ih_bytes, peer_id, port)
        except Exception:  # noqa: BLE001 - one dead tracker must not stop the rest
            return
        answered.append(url)
        listed.update(peers)
        for host, p in peers:
            dial(host, p)

    tracker_tasks = [asyncio.create_task(ask_tracker(u)) for u in trackers]
    gather_trackers = asyncio.gather(*tracker_tasks, return_exceptions=True)
    wait_found = asyncio.create_task(found.wait())
    try:
        # Return immediately as soon as any peer delivers verified metadata,
        # without waiting on slow or dead trackers.
        done, _ = await asyncio.wait(
            [wait_found, gather_trackers],
            timeout=max(0.5, end_at - time.monotonic()),
            return_when=asyncio.FIRST_COMPLETED,
        )
        while not found.is_set() and (rem := end_at - time.monotonic()) > 0:
            active = list(peer_tasks | incoming_tasks)
            if not active:
                if listener.port is None:
                    break
                # Wait briefly for NAT-traversing incoming peers after announce
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(found.wait(), timeout=min(rem, 2.0))
                break
            done, _ = await asyncio.wait(
                [wait_found, *active],
                timeout=rem,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if wait_found in done:
                break
    finally:
        wait_found.cancel()
        gather_trackers.cancel()
        if pending_metadata.get(ih_bytes) is on_incoming:
            del pending_metadata[ih_bytes]
        for task in (*tracker_tasks, *peer_tasks, *incoming_tasks):
            task.cancel()
        if all_tasks := (*tracker_tasks, *peer_tasks, *incoming_tasks, wait_found):
            await asyncio.gather(*all_tasks, return_exceptions=True)

    if not result:
        error = NoPeerHasIt if answered or tried else ResolveFailed
        e = error(
            f"cannot fetch transport for infohash {ih_hex} via ut_metadata "
            f"(tried {len(tried)} peers)"
        )
        e.trackers = len(answered), len(trackers), len(listed)  # for its card
        raise e
    t, raw = result[0]
    await asyncio.to_thread(_save_transport, ih_hex, raw)
    log.info(
        "%s: fetched transport for infohash %s via ut_metadata (%d B)",
        t.content_id[:8],
        ih_hex[:8],
        len(raw),
    )
    return _attach_fallback_trackers(t)
