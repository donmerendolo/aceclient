"""Peers to connect to: from trackers, from earlier sessions, and incoming ones;
dialling them, retrying the silent ones less and less, and remembering the good."""

import asyncio
import concurrent.futures
import contextlib
import contextvars
import ipaddress
import json
import logging
import random
import string
import threading
import time

from . import collect
from .config import backoff, cfg, state_path
from .listen import listener
from .net import addr_of, hostport
from .peer import Closed, Duplicate
from .trackers import announce, usable
from .wire import HP_REQUEST, MSG_NAMES, REQUEST, UNUSED_NAMES
from .writer import keep

log = logging.getLogger("ace")

THREADS = 16  # announce threads for all channels (a dead tracker blocks one 10 s)
MAX_CONNECTING = 60  # connection attempts in flight
REMEMBER = 8  # good peers kept per channel (peers.json), tried first
REMEMBER_CHANNELS = 10_000  # channels peers.json keeps peers for
ANNOUNCE_EVERY = 60.0  # between announce rounds while we have peers
ANNOUNCE_RETRY = 15.0  # between rounds while we have none
REJOIN_EVERY = 3.0  # retry interval for peers we hung up on to reconnect
RETRY_AFTER = 30.0  # wait before retrying a peer that failed, doubled each time
MAX_RETRY_WAIT = 600.0  # up to this

MAX_PEXED = 1000  # peers known through PEX at most: they come from anyone
# seconds connected before a peer that never gave, offered or asked for a piece may
# lose its place to one that comes when there is none left. In a big swarm 4 or 5
# of 20 places were theirs, for hours (a crawler, for one: it only wants our PEERS)
MUTE_AFTER = 60.0
MAX_KNOWN = 4096  # total known peers per channel (trackers + PEX)
MAX_ANNOUNCE_PEERS = 500  # peers taken from one tracker announce
BAN = 600.0  # seconds a peer that sent bad data is kept away (the engine: 300-600)

_announce_pool = None


def announce_pool():
    """Announces block a thread for up to 10 s on a dead tracker: their own pool,
    so a dozen dead ones can't hold up opening channels or serving playlists."""
    global _announce_pool
    if _announce_pool is None:
        _announce_pool = concurrent.futures.ThreadPoolExecutor(THREADS, "announce")
    return _announce_pool


_good_peers = None  # infohash hex -> ["host:port", ...], loaded on first use
_good_peers_lock = threading.Lock()


def good_peers():
    """Peers that gave us data, per channel: on reopening it we connect to them at
    once instead of waiting for the trackers and trying dead peers first."""
    global _good_peers
    if _good_peers is not None:
        return _good_peers
    with _good_peers_lock:
        if _good_peers is None:
            loaded = {}
            if path := state_path("peers.json"):
                try:
                    with open(path, encoding="utf-8") as f:
                        data = json.load(f)
                    if not isinstance(data, dict):
                        raise TypeError("expected a JSON object")
                    loaded = data
                except FileNotFoundError:
                    pass
                except (OSError, ValueError, TypeError) as e:
                    log.warning("ignoring %s: %r", path, e)
            _good_peers = loaded
    return _good_peers


def behind_warp(addr):
    # Cloudflare's WARP exits (104.28.0.0/16) don't accept incoming connections;
    # tried last, not left out
    return addr[0].startswith("104.28.")


class Connections:
    """new_peer(addr, incoming): a Peer for this swarm; gone(): one disconnected."""

    def __init__(self, t, peers, new_peer, gone):
        self.t, self.new_peer, self.gone = t, new_peer, gone
        # port we announce when not listening: fixed per stream so trackers keep one
        # entry for us instead of piling up a new one on every restart
        self.fixed_port = 20000 + int.from_bytes(t.infohash[:2], "big") % 40000
        self.peer_id = (
            b"R30------"
            + "".join(
                random.choices(string.ascii_letters + string.digits, k=11)
            ).encode()
        )
        self.ignored = set()  # addresses that turned out to be us
        self.tasks = set()
        self.fails = {}  # addr -> connection attempts in a row that got no answer
        self.rejoin = {}  # addr -> until when to retry it often (we hung up on it)
        self.banned = {}  # IP -> until when it is kept away (it sent bad data)
        remembered = good_peers().get(t.infohash.hex(), [])
        self.known = set(peers)
        self.remembered = set()
        for a in remembered if isinstance(remembered, list) else ():
            if isinstance(a, str):
                with contextlib.suppress(ValueError):
                    addr = addr_of(a)
                    self.known.add(addr)
                    self.remembered.add(addr)
        self.connected = {}  # addr -> Peer, connecting or connected
        self.failed = {}  # addr -> when it last failed
        self.rounds = 0  # completed tracker rounds
        self.trackers_ok = 0  # trackers that answered in the last round
        self.answered = set()  # peers that ever completed a handshake (real ones)
        self.pexed = set()  # peers other peers said they are connected to
        # the channel's context (see status.py): incoming peers are accepted from
        # the listener's task, and must still log as this channel's
        self.context = contextvars.copy_context()

    def spawn(self, coro):
        task = asyncio.create_task(coro, context=self.context.copy())
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    def dial(self, now):
        """Connect to known peers not connected, within the limits, leaving the
        ones that failed lately alone for a while."""
        for table in (self.banned, self.rejoin):
            for k in [k for k, until in table.items() if now >= until]:
                del table[k]
        idle = [
            a
            for a in self.known - set(self.connected)
            if now - self.failed.get(a, -1e9) > self.retry_wait(a)
            and now >= self.banned.get(a[0], 0)
        ]
        # reconnects first, then remembered good peers (peers.json), then PEX
        # peers (most tracker entries are stale), with WARP exits last in each tier
        idle.sort(
            key=lambda a: (
                a not in self.rejoin,
                a not in self.remembered,
                a not in self.pexed,
                behind_warp(a),
            )
        )
        established = self.established()
        slots = min(
            cfg.peers.max_peers - established,
            MAX_CONNECTING - (len(self.connected) - established),
        )
        for addr in idle[: max(0, slots)]:
            self.spawn(self.connect(addr))

    def established(self):
        return sum(p.since is not None for p in self.connected.values())

    def close(self):
        for t in self.tasks:
            t.cancel()

    @property
    def port(self):
        """Port we announce: the forwarded one while we accept incoming peers."""
        return listener.port or self.fixed_port

    def is_us(self, addr):
        # trackers hand us back our own entry: detected by public IP + forwarded
        # port when listening, or by our own peer_id in the handshake (ignored)
        return addr in self.ignored or listener.is_us(addr)

    def remember(self):
        """Keep the peers we connected to that sent us data, the best first."""
        best = sorted(
            (p for p in self.connected.values() if not p.incoming and p.got_bytes),
            key=lambda p: -p.got_bytes,
        )
        if not best:
            return
        key, peers = self.t.infohash.hex(), good_peers()
        new = [hostport(p.addr) for p in best]
        old = [a for a in peers.pop(key, []) if a not in new]
        peers[key] = (new + old)[:REMEMBER]  # last written goes last
        while len(peers) > REMEMBER_CHANNELS:
            del peers[next(iter(peers))]
        if path := state_path("peers.json"):
            keep(path, json.dumps(peers).encode(), "good peers")

    def reconnect(self, peers, now):
        for p in peers:
            p.kick()
            self.rejoin[p.addr] = now + cfg.stream.dead_after

    def ban(self, peer):
        """Hang up on a peer that sent bad data, and keep it away for BAN seconds."""
        self.banned[peer.addr[0]] = time.monotonic() + BAN
        if peer.writer:
            peer.writer.close()

    def accept(self, reader, writer, hs):
        """Take an incoming connection; False if we don't want it."""
        peername = writer.get_extra_info("peername")
        if not peername:
            return False
        addr = peername[:2]
        if addr in self.connected or time.monotonic() < self.banned.get(addr[0], 0):
            return False
        if self.established() >= cfg.peers.max_peers:
            if (mute := self.mute()) is None:
                return False
            log.info(
                "%s: hanging up on %s:%d, to make room: it never gave, offered or "
                "asked for anything",
                self.t.content_id[:8],
                *mute.addr,
            )
            mute.writer.close()
        self.spawn(self.connect(addr, (reader, writer, hs)))
        return True

    def mute(self):
        """The peer longest connected of those not worth a place, or None."""
        before = time.monotonic() - MUTE_AFTER
        return min(
            (
                p
                for p in self.connected.values()
                if p.since is not None
                and p.since < before
                and not p.is_emitter
                and not (p.have or p.got_bytes or p.seen[REQUEST] or p.seen[HP_REQUEST])
                and p.writer
                and not p.writer.transport.is_closing()  # hung up on already
            ),
            key=lambda p: p.since,
            default=None,
        )

    async def connect(self, addr, incoming=None):
        if addr in self.connected:
            if incoming:
                incoming[1].close()
            return
        peer = self.connected[addr] = self.new_peer(addr, incoming is not None)
        closed = False
        try:
            await peer.run(incoming)
        except Closed:  # said so in its own line; full, most likely: wait longer
            closed = True
            if incoming is None:
                self.failed[addr] = time.monotonic()
        except Duplicate as e:
            log.debug("peer %s:%d: %s", *addr, e)
            if e.args[0] == "that's us":
                self.ignored.add(addr)
                self.known.discard(addr)
            if incoming is None:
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
                msgs = ", ".join(
                    f"{(MSG_NAMES | UNUSED_NAMES).get(k, f'{k:#04x}')} {n}"
                    for k, n in sorted(peer.seen.items())
                )
                # closing the connection mid-read or resetting it is how peers
                # leave, official ones too: not an error of ours
                left = isinstance(e, (asyncio.IncompleteReadError, ConnectionError))
                log.info(
                    "peer %s:%d: %s after %.0fs connected, %.1f MB sent to it; "
                    "choked=%s pieces=%d; it sent %s",
                    *addr,
                    "left" if left else repr(e),
                    time.monotonic() - peer.since,
                    peer.uploaded / 1e6,
                    peer.choked,
                    len(peer.have),
                    msgs,
                )
            if incoming is None:
                self.failed[addr] = time.monotonic()
        finally:
            if self.connected.get(addr) is peer:
                del self.connected[addr]
            self.gone()  # its slot, if it had one, goes to someone else
            if peer.since is not None and (
                incoming is None or len(self.answered) < MAX_KNOWN
            ):
                self.answered.add(addr)
            if closed and incoming is None:  # each time, twice as long
                self.fails[addr] = self.fails.get(addr, 0) + 1
            elif peer.since is not None:
                self.fails.pop(addr, None)
            elif incoming is None:
                self.fails[addr] = self.fails.get(addr, 0) + 1

    def retry_wait(self, addr):
        """Peers that never answer are retried less and less often; peers we just
        hung up on to reconnect are retried every few seconds for a while."""
        if time.monotonic() < self.rejoin.get(addr, 0):
            return REJOIN_EVERY
        return backoff(self.fails.get(addr, 1), RETRY_AFTER, MAX_RETRY_WAIT)

    def from_pex(self, sender, peers):
        """The peers another peer is connected to (PEERS). Filtered as a tracker's
        are, with the sender's address in the tracker's place."""
        try:
            ref = ipaddress.ip_address(sender[0])
        except ValueError:
            return
        collect.pex(self.t.infohash, sender, peers)
        addrs = usable([(h, p) for h, p, pid in peers if pid != self.peer_id], ref)
        new = [
            a for a in dict.fromkeys(addrs) if a not in self.known and not self.is_us(a)
        ]
        new = new[
            : min(
                max(0, MAX_PEXED - len(self.pexed)), max(0, MAX_KNOWN - len(self.known))
            )
        ]
        self.known.update(new)
        self.pexed.update(new)
        if new:
            log.debug("peer %s:%d: %d new peers through PEX", *sender, len(new))

    async def announce(self, url):
        """Peers from one tracker, or None if it failed."""
        raw, start = [], time.monotonic()
        try:
            peers = await asyncio.get_running_loop().run_in_executor(
                announce_pool(),
                announce,
                url,
                self.t.infohash,
                self.peer_id,
                self.port,
                raw,
            )
        except Exception as e:  # noqa: BLE001 - a dead tracker is not fatal
            log.debug("%s: %r", url, e)
            collect.announce(
                self.t.infohash, url, time.monotonic() - start, None, repr(e)
            )
            return None
        collect.announce(self.t.infohash, url, time.monotonic() - start, raw)
        log.debug("%s: %d peers", url, len(peers))
        peers = [a for a in peers[:MAX_ANNOUNCE_PEERS] if not self.is_us(a)]
        room = max(0, MAX_KNOWN - len(self.known))
        if room:
            self.known.update(
                [a for a in dict.fromkeys(peers) if a not in self.known][:room]
            )
        return peers

    async def trackers(self):
        while True:
            urls = self.t.all_trackers(cfg.trackers.extra)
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
            await asyncio.sleep(ANNOUNCE_EVERY if self.connected else ANNOUNCE_RETRY)
