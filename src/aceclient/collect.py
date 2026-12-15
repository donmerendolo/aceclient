"""Collecting data on the channels in the lists ([collect]), to learn what tells a
live channel from a dead one without Ace's index (issue #10; docs/servidor.md).

Raw observations only, in an SQLite file; nothing here decides anything:
- Ace's index and the lists, each time they are downloaded (the whole text, or
  NULL when it is the same as the last time); the probes download the index
  (once per 5 min at most), so there is a copy from when each was made;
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
import contextlib
import contextvars
import hashlib
import json
import logging
import random
import socket
import sqlite3
import threading
import time
import zlib

from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from . import about, config
from .config import cfg, flat, state_path
from .net import hostport
from .writer import Writer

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
CREATE TABLE IF NOT EXISTS stalls (
    at REAL, infohash TEXT, source TEXT, secs REAL, piece INTEGER,
    went_on_at INTEGER, cause TEXT);
CREATE TABLE IF NOT EXISTS output_events (
    at REAL, infohash TEXT, source TEXT, event TEXT, secs REAL);
CREATE TABLE IF NOT EXISTS paces (
    at REAL, infohash TEXT, source TEXT, declared REAL, measured REAL, why TEXT);
CREATE TABLE IF NOT EXISTS resolves (
    at REAL, content_id TEXT, host TEXT, secs REAL, status INTEGER,
    retry_after REAL, outcome TEXT);
CREATE TABLE IF NOT EXISTS broadcasts (
    at REAL, infohash TEXT, source TEXT, sender TEXT, origin TEXT, origin_id TEXT,
    kind INTEGER, ttl INTEGER);
CREATE TABLE IF NOT EXISTS channels (
    opened REAL, closed REAL, content_id TEXT, infohash TEXT, video_after REAL,
    end_ TEXT);
CREATE TABLE IF NOT EXISTS pieces (
    at REAL, infohash TEXT, peer TEXT, idx INTEGER, made REAL, good INTEGER,
    secs REAL, bytes INTEGER, ended TEXT);
CREATE TABLE IF NOT EXISTS settings (at REAL, version TEXT, settings TEXT);
CREATE TABLE IF NOT EXISTS verdicts (at REAL, infohash TEXT, secs REAL, verdict TEXT);
CREATE TABLE IF NOT EXISTS probes (
    at REAL, infohash TEXT, peer TEXT, secs REAL, ended TEXT, handshake TEXT,
    bitfield TEXT, have TEXT, myinfo TEXT, last_piece TEXT, counts TEXT);
"""

# columns added to a table after its first version, at its end, in this order
ADDED = [
    ("nodes", "v INTEGER"),
    ("nodes", "platform INTEGER"),
    ("settings", "git_commit TEXT"),
]

MAX_TEXT = 300  # an error, a LAST_PIECE_V2 in hex: no more than this kept


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        # not WAL: its index is shared memory (an mmap of the -shm file), which
        # a folder shared into a VM over 9p doesn't have: "disk I/O error" on
        # the first write. The rollback journal only needs file locks
        self.db.execute("PRAGMA journal_mode=DELETE")
        self.db.executescript(SCHEMA)
        for table, column in ADDED:  # to a database from before they were
            with contextlib.suppress(sqlite3.OperationalError):  # there already
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN {column}")
        self.lock = threading.Lock()  # index and lists write from threads
        self.last = {}  # what was stored last: ("index",) / ("list", name) -> sha
        self.add("settings", *settings())  # what the rows from now on come from
        self.db.commit()

    def add(self, table, *row):
        with self.lock:
            if not self.db.in_transaction:  # until commit()
                self.db.execute("BEGIN")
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


def commit():
    """The rows added since the last one, to disk in one transaction: the writer
    runs it whenever it has caught up. One per row cost several syncs each."""
    if _store is None or _broken:
        return
    try:
        with _store.lock:
            if _store.db.in_transaction:
                _store.db.commit()
    except (sqlite3.Error, OSError) as e:
        stop(e)


_writer = Writer("collect", MAX_QUEUE, commit)


def store():
    """The open database, or None: collecting off, or stopped by an error."""
    global _store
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
            log.warning("collecting data on the listed channels in %s", path)
    return _store


def stop(e):
    global _broken
    _broken = True
    log.warning("collecting data stopped: %r", e)


def write(method):
    """Never lets collecting break what it watches: method(store) is run by the
    writer thread, in order; a disk error there stops collecting."""
    if (s := store()) is None:
        return

    def job():
        try:
            if not _broken:
                method(s)
        except (sqlite3.Error, OSError) as e:
            stop(e)

    if not _writer.put(job):
        stop(RuntimeError(f"the disk can't keep up ({MAX_QUEUE} writes waiting)"))


def row(table, *values):
    """One row added to a table, by the writer thread."""
    write(lambda s: s.add(table, *values))


def settings():
    """(now, aceclient's version, every setting in use as JSON, the commit its
    code comes from or None): with each change to the settings file too, since
    it is applied without a restart."""
    settings = json.dumps(flat(cfg), default=str)
    return time.time(), about.version(), settings, about.commit()


def settings_changed(changes):
    if _store is None:
        store()  # collecting just turned on: it opens with them
    else:
        row("settings", *settings())


config.listeners.append(settings_changed)


def source():
    return "probe" if probing.get() else "channel"


def addrs(peers):
    return json.dumps([hostport(p) for p in peers])


# the hooks: one line where each thing is seen


def index(raw, error=None):
    if raw is None:
        row("index_snapshots", time.time(), error[:MAX_TEXT], None, None)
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
            if not s.db.in_transaction:
                s.db.execute("BEGIN")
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
    row(
        "announces",
        time.time(),
        infohash.hex(),
        source(),
        tracker,
        round(secs, 3),
        error and error[:MAX_TEXT],
        None if peers is None else addrs(peers),
    )


def pex(infohash, sender, peers):
    row("pex", time.time(), infohash.hex(), source(), hostport(sender), addrs(peers))


def node(swarm, peer, nt, v=None, platform=None):
    """The node type, engine version and platform a peer's EXTEND says."""
    row(
        "nodes",
        time.time(),
        swarm.t.infohash.hex(),
        source(),
        hostport(peer),
        nt,
        v,
        platform,
    )


def stall(t, secs, piece, went_on_at, cause):
    """The video stopped secs at piece, went on at went_on_at (another piece if it
    jumped), for this cause (stall.py)."""
    row(
        "stalls",
        time.time(),
        t.infohash.hex(),
        source(),
        round(secs, 3),
        piece,
        went_on_at,
        cause[:MAX_TEXT],
    )


def output_event(infohash, event, secs):
    """What the output's timeline saw: a repeat, timestamps jumping, audio apart
    from the video (ts.Timeline)."""
    row("output_events", time.time(), infohash.hex(), source(), event, secs)


def pace(t, measured, why):
    """Seconds per piece: as declared (content over bitrate) and as measured from
    the emitter's stamps; why: "first" measured, or "closed" with the channel."""
    declared = t.content_len / t.bitrate
    row("paces", time.time(), t.infohash.hex(), source(), declared, measured, why)


def resolve(cid, host, secs, status, retry_after, outcome):
    """One request to a resolving server: its HTTP status if it was an error, the
    wait it asked for, and what came of it ("ok", "unknown", or the error)."""
    row(
        "resolves",
        time.time(),
        cid,
        host,
        round(secs, 3),
        status,
        retry_after,
        outcome[:MAX_TEXT],
    )


def broadcast(swarm, sender, m):
    """A BROADCAST_V2 (docs/protocolo.md) a peer passed on: who originated it (the
    emitter, for LAST_PIECE_V2, kind 4), of what kind, and how many hops it has left.
    m is at least 44 bytes."""
    port = int.from_bytes(m[13:15], "big")
    row(
        "broadcasts",
        time.time(),
        swarm.t.infohash.hex(),
        source(),
        hostport(sender),
        f"{socket.inet_ntoa(m[9:13])}:{port}",
        m[15:35].hex(),
        m[43],
        int.from_bytes(m[5:7], "big"),
    )


def channel(t, opened, video_after, end):
    row(
        "channels",
        opened,
        time.time(),
        t.content_id,
        t.infohash.hex(),
        video_after,
        end,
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
            row(
                "scrapes",
                start,
                url,
                round(time.time() - start, 3),
                error,
                json.dumps([ih.hex() for ih in batch]),
                counts,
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
    from .probe import probe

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
            # Ace's index as it was then (downloaded at most once per 5 min):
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
