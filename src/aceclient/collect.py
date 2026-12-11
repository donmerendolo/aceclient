"""Collecting data on the channels in the lists ([collect]), to learn what tells a
live channel from a dead one without Ace's index (issue #10; docs/servidor.md).

Raw observations only, in an SQLite file; nothing here decides anything:
- Ace's index and the lists, each time they are downloaded (the whole text, or
  NULL when it is the same as the last time); the probes download the index
  (once per index.ttl at most), so there is a copy from when each was made;
- each transport file seen;
- every tracker announce, by the open channels and by the probes: the peers as
  the tracker gave them, before any filtering;
- scrapes: each tracker asked, in batches, how many peers each listed channel
  has (counts only), every `scrape_every`;
- every PEERS (PEX) message and every node type (EXTEND `nt`) a peer states;
- each opened channel: when, how long until video, how it ended;
- the probes: each listed channel, in turn, spread evenly over a round, opened
  as for a viewer (its swarm connects as a channel's does) but asking for just
  one piece: the newest one a peer announced (HAVE), whole. Kept: what each
  peer said (handshake, BITFIELD, HAVE, MYINFO, LAST_PIECE_V2...), whether the
  piece came whole, signed with the channel's key, and its time as the emitter
  stamped it (the piece itself is thrown away), and the verdict: "got its
  piece", or what a viewer would have been told (no video in time...). The
  peers that sent it are remembered for the next viewer, as a channel's are.

A disk error stops the collecting, with a warning; aceclient goes on. The
writes are made by a thread of their own, in order: a slow disk never holds up
the event loop, and so the video."""

import asyncio
import contextvars
import hashlib
import json
import logging
import queue
import random
import sqlite3
import struct
import threading
import time
import zlib

from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from .bencode import bdecode
from .config import cfg, state_path

log = logging.getLogger("ace")

# set in a probe's tasks: what it logs is not shown, what it sees is a probe's
probing = contextvars.ContextVar("probing", default=False)

SCHEMA = """
CREATE TABLE IF NOT EXISTS index_snapshots (at REAL, error TEXT, sha TEXT, body BLOB);
CREATE TABLE IF NOT EXISTS lists (at REAL, name TEXT, sha TEXT, body BLOB);
CREATE TABLE IF NOT EXISTS transports (
    content_id TEXT, sha TEXT, at REAL, infohash TEXT, pubkey TEXT, name TEXT,
    trackers TEXT, body BLOB, PRIMARY KEY (content_id, sha));
CREATE TABLE IF NOT EXISTS announces (
    at REAL, infohash TEXT, source TEXT, tracker TEXT, secs REAL, error TEXT,
    peers TEXT);
CREATE TABLE IF NOT EXISTS scrapes (
    at REAL, tracker TEXT, secs REAL, error TEXT, asked TEXT, counts TEXT);
CREATE TABLE IF NOT EXISTS pex (
    at REAL, infohash TEXT, source TEXT, sender TEXT, peers TEXT);
CREATE TABLE IF NOT EXISTS nodes (
    at REAL, infohash TEXT, source TEXT, peer TEXT, nt INTEGER);
CREATE TABLE IF NOT EXISTS channels (
    opened REAL, closed REAL, content_id TEXT, infohash TEXT, video_after REAL,
    end_ TEXT);
CREATE TABLE IF NOT EXISTS pieces (
    at REAL, infohash TEXT, peer TEXT, idx INTEGER, made REAL, good INTEGER,
    secs REAL, bytes INTEGER, ended TEXT);
CREATE TABLE IF NOT EXISTS verdicts (at REAL, infohash TEXT, secs REAL, verdict TEXT);
CREATE TABLE IF NOT EXISTS probes (
    at REAL, infohash TEXT, peer TEXT, secs REAL, ended TEXT, handshake TEXT,
    bitfield TEXT, have TEXT, myinfo TEXT, last_piece TEXT, counts TEXT);
"""

MAX_TEXT = 300  # an error, a LAST_PIECE_V2 in hex: no more than this kept


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        # not WAL: its index is shared memory (an mmap of the -shm file), which
        # a folder shared into a VM over 9p doesn't have: "disk I/O error" on
        # the first write. The rollback journal only needs file locks
        self.db.execute("PRAGMA journal_mode=DELETE")
        self.db.executescript(SCHEMA)
        self.lock = threading.Lock()  # index and lists write from threads
        self.last = {}  # what was stored last: ("index",) / ("list", name) -> sha

    def add(self, table, *row):
        with self.lock:
            self.db.execute(
                f"INSERT INTO {table} VALUES ({','.join('?' * len(row))})", row
            )

    def text(self, key, table, data, *row):
        """A text downloaded again: the whole of it only when it changed."""
        sha = hashlib.sha256(data).hexdigest()
        changed = self.last.get(key) != sha
        self.last[key] = sha
        self.add(
            table, time.time(), *row, sha, zlib.compress(data) if changed else None
        )


_store = None
_broken = False
_opening = threading.Lock()  # the first writes can come from threads at once
MAX_QUEUE = 10000  # writes waiting for the disk at most: more, and collecting stops
_queue = queue.Queue(MAX_QUEUE)  # (context, store, method, args) to write
_writer = None  # the thread that writes them, once started


def store():
    """The open database, or None: collecting off, or stopped by an error."""
    global _store, _writer
    if not cfg.collect.enabled or _broken:
        return None
    with _opening:
        if _store is None and not _broken:
            path = (
                cfg.collect.db
                or state_path("collect.sqlite")
                or "aceclient-collect.sqlite"
            )
            try:
                _store = Store(path)
            except (sqlite3.Error, OSError) as e:
                stop(e)
                return None
            if _writer is None:
                _writer = threading.Thread(target=writer, name="collect", daemon=True)
                _writer.start()
            log.warning("collecting data on the listed channels in %s", path)
    return _store


def stop(e):
    global _broken
    _broken = True
    log.warning("collecting data stopped: %r", e)


def write(method, *args):
    """Never lets collecting break what it watches: queued for the writer, with
    the caller's context (a probe's rows say so, see source())."""
    if (s := store()) is None:
        return
    try:
        _queue.put_nowait((contextvars.copy_context(), s, method, args))
    except queue.Full:
        stop(RuntimeError(f"the disk can't keep up ({MAX_QUEUE} writes waiting)"))


def writer():
    """The one thread that writes, in the order the writes were asked for."""
    while True:
        context, s, method, args = _queue.get()
        try:
            if not _broken:
                context.run(method, s, *args)
        except (sqlite3.Error, OSError) as e:
            stop(e)
        finally:
            _queue.task_done()


def source():
    return "probe" if probing.get() else "channel"


def addrs(peers):
    return json.dumps([f"{p[0]}:{p[1]}" for p in peers])


# the hooks: one line where each thing is seen


def index(raw, error=None):
    if raw is None:
        write(
            lambda s: s.add(
                "index_snapshots", time.time(), error[:MAX_TEXT], None, None
            )
        )
    else:
        write(lambda s: s.text(("index",), "index_snapshots", raw, None))


def playlist(name, text):
    write(lambda s: s.text(("list", name), "lists", text.encode(), name))


def transport(t):
    def add(s):
        raw = getattr(t, "raw", b"")
        key = (
            t.pubkey.public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
            if t.pubkey
            else b""
        )
        with s.lock:
            s.db.execute(
                "INSERT OR IGNORE INTO transports VALUES (?,?,?,?,?,?,?,?)",
                (
                    t.content_id,
                    hashlib.sha256(raw).hexdigest(),
                    time.time(),
                    t.infohash.hex(),
                    hashlib.sha256(key).hexdigest(),
                    t.name,
                    json.dumps(t.trackers),
                    raw,
                ),
            )

    write(add)


def announce(infohash, tracker, secs, peers, error=None):
    write(
        lambda s: s.add(
            "announces",
            time.time(),
            infohash.hex(),
            source(),
            tracker,
            round(secs, 3),
            error and error[:MAX_TEXT],
            None if peers is None else addrs(peers),
        )
    )


def pex(infohash, sender, peers):
    write(
        lambda s: s.add(
            "pex",
            time.time(),
            infohash.hex(),
            source(),
            f"{sender[0]}:{sender[1]}",
            addrs(peers),
        )
    )


def node(swarm, peer, nt):
    write(
        lambda s: s.add(
            "nodes",
            time.time(),
            swarm.t.infohash.hex(),
            source(),
            f"{peer[0]}:{peer[1]}",
            nt,
        )
    )


def channel(t, opened, video_after, end):
    write(
        lambda s: s.add(
            "channels",
            opened,
            time.time(),
            t.content_id,
            t.infohash.hex(),
            video_after,
            end,
        )
    )


# the probes


class Heard:
    """What one peer said while listened to: counts and the values that move,
    every one bounded (a peer can send anything)."""

    def __init__(self):
        self.counts, self.handshake, self.bitfield = {}, None, None
        self.have = {"n": 0, "lo": None, "hi": None}
        self.myinfo = {"n": 0, "first_r": None, "last_r": None}
        self.last_piece = {"n": 0, "first": None, "last": None}

    def take(self, m):
        k = m[0]
        self.counts[k] = self.counts.get(k, 0) + 1
        try:
            if k == 4 and len(m) >= 9:  # HAVE
                (i,) = struct.unpack(">Q", m[1:9])
                h = self.have
                h["n"] += 1
                h["lo"] = i if h["lo"] is None else min(h["lo"], i)
                h["hi"] = i if h["hi"] is None else max(h["hi"], i)
            elif k == 5 and len(m) >= 13 and self.bitfield is None:  # BITFIELD
                first, count = struct.unpack(">QI", m[1:13])
                bits = m[13:]
                n = min(count, len(bits) * 8)
                got = [i for i in range(n) if bits[i >> 3] & (0x80 >> (i & 7))]
                self.bitfield = {
                    "first": first,
                    "count": count,
                    "n": len(got),
                    "lo": first + got[0] if got else None,
                    "hi": first + got[-1] if got else None,
                }
            elif k == 0x0B and len(m) < 4096:  # MYINFO
                info = bdecode(m[1:])
                r = info.get(b"r") if isinstance(info, dict) else None
                self.myinfo["n"] += 1
                if isinstance(r, int):
                    self.myinfo["last_r"] = r
                    if self.myinfo["first_r"] is None:
                        self.myinfo["first_r"] = r
            elif k == 0x14 and len(m) > 2 and m[1] == 0 and len(m) < 1 << 16:
                hs = bdecode(m[2:])
                if isinstance(hs, dict):
                    self.handshake = {
                        key: hs.get(key.encode())
                        for key in ("nt", "lsp", "v", "p")
                        if isinstance(hs.get(key.encode()), int)
                    }
            elif (
                k == 0x24 and len(m) >= 44 and m[43] == 4
            ):  # BROADCAST_V2: LAST_PIECE_V2
                lp = self.last_piece
                lp["n"] += 1
                lp["last"] = m[1:].hex()[:MAX_TEXT]
                if lp["first"] is None:
                    lp["first"] = lp["last"]
        except (ValueError, IndexError, TypeError, RecursionError, struct.error):
            pass  # kept as counted, not decoded


class Ear:
    """A probe swarm's recorder (the hook peer.py calls for every message)."""

    def __init__(self):
        self.heard = {}  # addr -> Heard

    def wire(self, addr, way, data, kind=None):
        if way == "in" and kind is None and data:
            self.heard.setdefault(addr, Heard()).take(data)

    def piece(self, *args):
        pass


class Fetch:
    """The one piece a probe asks for: its chunks go here instead of the swarm's
    Pieces (which the rest of the swarm still reads), assembled, checked and
    thrown away."""

    def __init__(self, t):
        self.t, self.peer, self.idx, self.parts = t, None, None, {}
        self.made = self.started = self.finished = self.result = None

    def ask(self, peer, idx):
        from .peer import Peer

        self.peer, self.idx, self.started = peer, idx, time.monotonic()
        Peer.request(peer, idx)  # the real one: a probe's peers ask for nothing

    def got_chunk(self, peer, idx, chunk, data, ts=0.0):
        t = self.t
        size = min(t.chunk_len, t.piece_len - chunk * t.chunk_len)
        if peer is not self.peer or idx != self.idx or self.result:
            return False
        if not 0 <= chunk < t.n_chunks or len(data) != size:
            return False
        self.parts[chunk] = data
        peer.got_bytes += len(data)  # what remember() keeps good peers by
        if self.made is None:
            self.made = ts
        if len(self.parts) == t.n_chunks:
            piece = b"".join(self.parts[c] for c in range(t.n_chunks))
            self.parts = {}
            peer.forget(idx)
            self.result = ("whole", t.verify(piece))
            self.finished = time.monotonic()
        return False

    def bytes(self):
        return (
            sum(map(len, self.parts.values())) if not self.result else self.t.piece_len
        )


def probe_swarm(t):
    """A channel's own swarm, so it connects as a viewer's would: the same peers
    (remembered ones, PEX first, incoming ones), limits, retries and deadline.
    But it asks for nothing but its Fetch's one piece, and plays nothing."""
    from .channel import Output
    from .peer import Peer
    from .swarm import Swarm

    class Quiet(Peer):
        def request(self, *args, **kwargs):
            pass

        async def run(self, incoming=None):
            start, ended = time.monotonic(), "closed by the peer"
            try:
                await super().run(incoming)
            except asyncio.CancelledError:
                ended = "probe over" + ("" if self.since else ", still connecting")
                raise
            except Exception as e:  # whatever it was, it is data
                ended = repr(e)[:MAX_TEXT]
                raise
            finally:
                if incoming is not None:
                    ended = f"incoming, {ended}"
                heard(sw, self.addr, round(time.monotonic() - start, 3), ended)

    sw = Swarm(t, [], Output(t.content_id[:8]))
    sw.peers.new_peer = lambda addr, incoming: Quiet(sw, addr, incoming)
    sw.recorder = Ear()
    sw.fetch = Fetch(t)
    sw.pieces.got_chunk = sw.fetch.got_chunk
    sw.schedule = lambda: ask_newest(sw)
    # the channel's own verdict (no video in time...), or the probe is done
    sw.dead = lambda now: "got its piece" if sw.fetch.result else Swarm.dead(sw, now)
    return sw


def ask_newest(sw):
    """Once a connected peer announces a piece (HAVE), ask it for the newest one
    announced, whole; another peer if that one leaves without it."""
    f = sw.fetch
    if f.result or (f.peer and sw.connected.get(f.peer.addr) is f.peer):
        return
    newest = [
        (h.have["hi"], a)
        for a, h in sw.recorder.heard.items()
        if h.have["n"] and getattr(sw.connected.get(a), "since", None) is not None
    ]
    if newest:
        idx, addr = max(newest)
        f.parts = {}
        f.ask(sw.connected[addr], idx)


def write_fetch(sw):
    f = sw.fetch
    if f.peer is None:
        return
    ended, good = f.result or ("not whole in time", None)
    write(
        lambda s: s.add(
            "pieces",
            time.time(),
            sw.t.infohash.hex(),
            f"{f.peer.addr[0]}:{f.peer.addr[1]}",
            f.idx,
            f.made,
            good,
            round((f.finished or time.monotonic()) - f.started, 3),
            f.bytes(),
            ended,
        )
    )


def heard(sw, addr, secs, ended):
    """One peer of a probe, once it is gone: what it said."""
    h = sw.recorder.heard.get(addr, Heard())
    write(
        lambda s: s.add(
            "probes",
            time.time(),
            sw.t.infohash.hex(),
            f"{addr[0]}:{addr[1]}",
            secs,
            ended,
            json.dumps(h.handshake),
            json.dumps(h.bitfield),
            json.dumps(h.have),
            json.dumps(h.myinfo),
            json.dumps(h.last_piece),
            json.dumps({hex(k): n for k, n in h.counts.items()}),
        )
    )


async def probe(cid):
    """One channel, opened as for a viewer, until its first piece comes or it
    gets the verdict a viewer would."""
    from .listen import swarms
    from .swarm import ChannelDead
    from .transport import load_source

    probing.set(True)
    t = await asyncio.to_thread(load_source, cid)  # kept: no request (see run)
    if t.infohash in swarms:  # open for a viewer: what it sees is kept already
        return
    transport(t)
    sw, start = probe_swarm(t), time.monotonic()
    try:
        await sw.run()
    except ChannelDead as e:
        verdict = str(e)[:MAX_TEXT]
    write_fetch(sw)
    write(
        lambda s: s.add(
            "verdicts",
            time.time(),
            t.infohash.hex(),
            round(time.monotonic() - start, 3),
            verdict,
        )
    )


def quiet(record):
    """What a probe logs is not for the user: only errors (bugs) go through."""
    return record.levelno >= logging.ERROR or not probing.get()


def listed():
    """The listed channels whose transport file is kept: nothing to resolve."""
    from .resolver import resolver
    from .transport import have_transport

    return [c for c in resolver.listed() if have_transport(c)]


async def run():
    log.addFilter(quiet)
    await asyncio.gather(probes(), scrapes())


async def scrapes():
    """Every scrape_every: each tracker of the listed channels, its channels in
    batches, one batch at a time; the trackers side by side."""
    from .trackers import SCRAPE_BATCH, scrape
    from .transport import load_source

    def group():
        by = {}
        for cid in listed():
            try:
                t = load_source(cid)
            except Exception:  # noqa: BLE001, S112 - a damaged copy: left out this time
                continue
            for url in dict.fromkeys(t.trackers + cfg.trackers.extra):
                by.setdefault(url, {})[t.infohash] = None
        return by

    async def one(url, infohashes):
        for i in range(0, len(infohashes), SCRAPE_BATCH):
            batch, start, counts, error = (
                infohashes[i : i + SCRAPE_BATCH],
                time.time(),
                None,
                None,
            )
            try:
                got = await asyncio.to_thread(scrape, url, batch)
                counts = json.dumps({ih.hex(): list(n) for ih, n in got.items()})
            except Exception as e:  # noqa: BLE001 - no answer is data too
                error = repr(e)[:MAX_TEXT]
            write(
                lambda s, b=batch, st=start, c=counts, er=error: s.add(
                    "scrapes",
                    st,
                    url,
                    round(time.time() - st, 3),
                    er,
                    json.dumps([ih.hex() for ih in b]),
                    c,
                )
            )
            await asyncio.sleep(1)  # one packet a second to each tracker at most

    while True:
        start = time.monotonic()
        if store() is not None:
            by = await asyncio.to_thread(group)
            await asyncio.gather(*(one(u, list(ihs)) for u, ihs in by.items()))
        await asyncio.sleep(
            max(1.0, start + cfg.collect.scrape_every - time.monotonic())
        )


async def probes():
    """Rounds over the listed channels, one channel every `every / count`
    seconds: a steady trickle, not a burst."""
    from . import playlist
    from .index import live_index  # they import this module

    loop = asyncio.get_running_loop()
    tasks = set()
    while True:
        if store() is None:
            await asyncio.sleep(60)
            continue
        # not before the lists are loaded: a round has the channels it starts with
        cids = await asyncio.to_thread(listed) if playlist.loaded else []
        if not cids:
            await asyncio.sleep(60)
            continue
        random.shuffle(cids)
        start, every = loop.time(), cfg.collect.every
        for i, cid in enumerate(cids):
            await asyncio.sleep(max(0.0, start + i * every / len(cids) - loop.time()))
            if store() is None:
                break
            # Ace's index as it was then (downloaded at most once per index.ttl):
            # otherwise it is only fetched when a channel is opened
            await asyncio.to_thread(live_index)
            task = asyncio.create_task(probe(cid), context=contextvars.Context())
            tasks.add(task)
            task.add_done_callback(tasks.discard)
            task.add_done_callback(report)
        await asyncio.sleep(max(1.0, start + every - loop.time()))


def report(task):
    if not task.cancelled() and (e := task.exception()) is not None:
        log.debug("collect: a probe failed: %r", e)
