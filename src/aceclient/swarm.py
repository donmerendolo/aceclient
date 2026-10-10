"""Downloading one live stream: finding peers, scheduling pieces, writing them in order."""

import asyncio
import hashlib
import logging
import random
import string
import time

from cryptography.hazmat.primitives.asymmetric import ed25519
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from .bencode import bencode
from .config import cfg
from .listen import listener, swarms
from .peer import Duplicate, Peer
from .trackers import announce
from .transport import ENGINE_CODE

log = logging.getLogger("ace")

OUTLIER = 64  # ignore HAVE claims this many pieces beyond what most peers report
NO_PEERS_ROUNDS = 1  # tracker rounds after which, if no peer ever answered, give up
STATS_EVERY = 30.0  # seconds between status lines (with -v)


class ChannelDead(Exception):
    pass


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
        self.signed = (None, b"")  # (port, extended handshake) last signed
        self.ignored = set()  # addresses that turned out to be us
        self.tasks = set()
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
        self.newest = None  # live edge seen by the last schedule()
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

    def handshake(self):
        if self.signed[0] != self.port:
            self.signed = (self.port, self.signed_handshake())
        return self.signed[1]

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
        behind = int(cfg.stream.start_behind * self.t.bitrate / self.t.content_len)
        now = time.monotonic()
        if self.next is None:
            self.next = max(newest - behind, min(min(p.have) for p in peers if p.have))
            self.progress_at = now
            log.info("starting at piece %d (newest %d)", self.next, newest)
        # flush in-order pieces
        self.newest = newest
        while self.next in self.done:
            data = self.done.pop(self.next)
            self.out(data)
            self.written += len(data)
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
                if later and now - self.stall_since > cfg.stream.stall_skip:
                    log.warning(
                        "piece %d unavailable, skipping to %d", self.next, later[0]
                    )
                    self.next, self.stall_since, self.progress_at = later[0], None, now
            # peers claim to have it but nothing arrives: jump ahead to near the live edge
            else:
                self.stall_since = None
                if now - self.progress_at <= cfg.stream.stall_resync:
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
                if now - t0 > cfg.peers.request_timeout or i < self.next:
                    p.forget(i)
            for i in [i for i in p.have if i < self.next - 64]:
                p.have.discard(i)
        # request missing pieces in order, each from one unchoked peer that has it
        busy = {i for p in peers for i in p.pending}
        # enough pieces per peer to keep max_inflight chunk requests going, plus one
        per_peer = -(-cfg.peers.max_inflight // self.t.n_chunks) + 1
        for i in range(self.next, min(self.next + cfg.peers.window, newest + 1)):
            if i in self.done or i in busy:
                continue
            cands = [
                p
                for p in peers
                if not p.choked and i in p.have and len(p.pending) < per_peer
            ]
            if cands:
                min(cands, key=lambda p: len(p.pending)).request(i)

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
            log.info("peer %s:%d: %s", *addr, e)
            if e.args[0] == "that's us":
                self.ignored.add(addr)
                self.known.discard(addr)
            self.failed[addr] = time.monotonic()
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
        try:
            peers = await asyncio.to_thread(
                announce, url, self.t.infohash, self.peer_id, self.port
            )
            log.info("%s: %d peers", url, len(peers))
            self.known.update(a for a in peers if not self.is_us(a))
        except Exception as e:  # noqa: BLE001 - a dead tracker is not fatal
            log.info("%s: %r", url, e)

    async def trackers(self):
        while True:
            urls = dict.fromkeys(self.t.trackers + cfg.trackers.extra)
            # all trackers at once: a dead one delays nobody
            await asyncio.gather(*(self.announce(u) for u in urls))
            self.rounds += 1
            await asyncio.sleep(
                cfg.trackers.interval if self.connected else cfg.trackers.retry_interval
            )

    async def run(self):
        swarms[self.t.infohash] = self
        try:
            await self.loop()
        finally:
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
                if now - self.failed.get(a, -1e9) > cfg.peers.retry_after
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
            if now - self.stats_at >= STATS_EVERY:
                self.stats(now)
            if dead := self.dead(now):
                self.log_connecting(now)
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
        log.info(
            "%s: out %.0f KB/s%s, %d peers (%d unchoked, %d incoming)",
            self.t.content_id[:8],
            out,
            live,
            sum(p.since is not None for p in self.connected.values()),
            sum(not p.choked for p in self.connected.values()),
            sum(p.incoming and p.since is not None for p in self.connected.values()),
        )

    def log_connecting(self, now):
        """Say what the attempts cut short by the channel's end were stuck on."""
        stuck = [
            f"{a[0]}:{a[1]} ("
            + (
                f"TCP up {now - p.tcp_at:.0f}s, no handshake"
                if p.tcp_at
                else f"no TCP after {now - p.started:.0f}s"
            )
            + ")"
            for a, p in self.connected.items()
            if p.since is None
        ]
        if stuck:
            log.info("still connecting when the channel ended: %s", ", ".join(stuck))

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
        if (
            self.rounds >= NO_PEERS_ROUNDS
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
