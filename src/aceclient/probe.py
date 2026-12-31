"""The probes of [collect] (docs/servidor.md): each listed channel opened as for
a viewer, with a channel's own swarm, but asking for one piece only, the newest a
peer announced, to see that it is the channel's video. Kept: what each peer
said, that piece's checks, and the verdict a viewer would have got."""

import asyncio
import contextvars
import json
import logging
import random
import time

from . import collect, playlist
from .collect import MAX_TEXT, row
from .config import cfg
from .index import live_index
from .listen import swarms
from .metadata import BOOTSTRAP_TRACKERS, infohash_of, resolve_infohash, valid_infohash
from .net import hostport
from .peer import Peer
from .resolver import resolver
from .swarm import ChannelDead, Swarm
from .trackers import SCRAPE_BATCH, scrape_async
from .transport import ResolveFailed, have_transport, load_source
from .wire import (
    BITFIELD,
    BROADCAST_V2,
    EXTEND,
    HAVE,
    LOST,
    MYINFO,
    decode_bitfield,
    decode_broadcast,
    decode_extend,
    decode_have,
    decode_myinfo,
    valid_chunk,
)

log = logging.getLogger("ace")


class Heard:
    """What one peer said while listened to: counts and the values that move,
    every one bounded (a peer can send anything)."""

    def __init__(self, start=None):
        self.start = time.monotonic() if start is None else start
        self.counts, self.handshake, self.bitfield = {}, None, None
        self.have = {"n": 0, "lo": None, "hi": None}
        self.myinfo = {"n": 0, "first_r": None, "last_r": None}
        self.last_piece = {"n": 0, "first": None, "last": None}
        self.timings = {}  # first seen (seconds since probe start): hs, bf, have, lp

    def take(self, m, now=None):
        k = m[0]
        self.counts[k] = self.counts.get(k, 0) + 1
        dt = round((time.monotonic() if now is None else now) - self.start, 3)
        if k == HAVE and (i := decode_have(m)) is not None:
            h = self.have
            h["n"] += 1
            h["lo"] = i if h["lo"] is None else min(h["lo"], i)
            h["hi"] = i if h["hi"] is None else max(h["hi"], i)
            self.timings.setdefault("have", dt)
        elif (
            k == BITFIELD
            and self.bitfield is None
            and (bf := decode_bitfield(m)) is not None
        ):
            first, count, bits = bf
            n_bits = 0
            lo = hi = None
            full, rem = divmod(count, 8)
            for idx in range(full + bool(rem)):
                b = bits[idx]
                if idx == full:
                    b &= 0xFF << (8 - rem)
                if b:
                    n_bits += b.bit_count()
                    if lo is None:
                        lo = first + idx * 8 + (8 - b.bit_length())
                    hi = first + idx * 8 + (8 - (b & -b).bit_length())
            self.bitfield = {
                "first": first,
                "count": count,
                "n": n_bits,
                "lo": lo,
                "hi": hi,
            }
            self.timings.setdefault("bf", dt)
        elif k == MYINFO and (info := decode_myinfo(m)) is not None:
            r = info.get(b"r")
            self.myinfo["n"] += 1
            if isinstance(r, int) and not isinstance(r, bool):
                self.myinfo["last_r"] = r
                if self.myinfo["first_r"] is None:
                    self.myinfo["first_r"] = r
        elif (
            k == EXTEND
            and self.handshake is None
            and (hs := decode_extend(m)) is not None
        ):
            self.handshake = {
                key: hs.get(key.encode())
                for key in ("nt", "lsp", "v", "p")
                if isinstance(hs.get(key.encode()), int)
                and not isinstance(hs.get(key.encode()), bool)
            }
            self.timings.setdefault("hs", dt)
        elif (
            k == BROADCAST_V2
            and (bc := decode_broadcast(m)) is not None
            and bc[2] == 4  # LAST_PIECE_V2
        ):
            lp = self.last_piece
            lp["n"] += 1
            lp["last"] = m[1:].hex()[:MAX_TEXT]
            if lp["first"] is None:
                lp["first"] = lp["last"]
            self.timings.setdefault("lp", dt)


class Fetch:
    """The one piece a probe asks for: its chunks go here via ProbeSwarm.on_chunk,
    assembled, checked and thrown away."""

    def __init__(self, t):
        self.t, self.peer, self.idx, self.parts = t, None, None, {}
        self.made = self.started = self.finished = self.result = None

    def ask(self, peer, idx):
        self.peer, self.idx, self.started = peer, idx, time.monotonic()
        self.parts, self.made = {}, None
        peer.ask_piece(idx)

    def got_chunk(self, peer, idx, chunk, data, ts=0.0):
        t = self.t
        if peer is not self.peer or idx != self.idx or self.result:
            return False
        if not valid_chunk(t, chunk, data) or chunk in self.parts:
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


class Quiet(Peer):
    """A probe's peer: asks for nothing itself, and leaves a row saying what it
    said once it is gone."""

    def __init__(self, swarm, addr, incoming=False):
        super().__init__(swarm, addr, incoming)
        self.announced = set()  # still available by HAVE, excluding BITFIELD alone

    def on_message(self, m):
        changed = super().on_message(m)
        if m[0] == HAVE and (idx := decode_have(m)) in self.have:
            self.announced.add(idx)  # bounded by the peer's have set
        elif m[0] == LOST and changed:
            self.announced.intersection_update(self.have)
        return changed

    def request(self, *args, **kwargs):
        pass

    def ask_piece(self, idx):
        """Explicitly request the single probe piece."""
        super().request(idx)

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
            origin = (
                "incoming"
                if incoming is not None
                else "remembered"
                if self.addr in self.swarm.peers.remembered
                else "pex"
                if self.addr in self.swarm.peers.pexed
                else "tracker"
            )
            h = self.swarm.heard.get(self.addr)
            row(
                "probes",
                time.time(),
                self.swarm.t.infohash.hex(),
                hostport(self.addr),
                round(time.monotonic() - start, 3),
                ended,
                None if not h or h.handshake is None else json.dumps(h.handshake),
                None if not h or h.bitfield is None else json.dumps(h.bitfield),
                None if not h or not h.have["n"] else json.dumps(h.have),
                None if not h or not h.myinfo["n"] else json.dumps(h.myinfo),
                None if not h or not h.last_piece["n"] else json.dumps(h.last_piece),
                None
                if not h or not h.counts
                else json.dumps({hex(k): n for k, n in h.counts.items()}),
                origin,
                None if not h or not h.timings else json.dumps(h.timings),
            )


class ProbeSwarm(Swarm):
    """A channel's own swarm, so it connects as a viewer's would: the same peers
    (remembered ones, PEX first, incoming ones), limits, retries and deadline.
    But it asks for nothing but its Fetch's one piece, and plays nothing."""

    peer_class = Quiet

    def __init__(self, t):
        super().__init__(t, [], lambda _: None)
        self.heard = {}  # addr -> Heard
        self.fetch = Fetch(t)

    def on_wire(self, addr, way, data, kind=None):
        if way == "in" and kind is None and data:
            self.heard.setdefault(addr, Heard(self.opened_at)).take(data)

    def on_chunk(self, peer, idx, chunk, data, ts):
        return self.fetch.got_chunk(peer, idx, chunk, data, ts)

    def schedule(self):
        """Once an unchoked peer announces a piece (HAVE), ask it for the newest
        one announced, whole; another peer if that one leaves, chokes or loses it."""
        f = self.fetch
        if f.result or (
            f.peer
            and self.connected.get(f.peer.addr) is f.peer
            and not f.peer.choked
            and f.idx in f.peer.pending
        ):
            return
        newest = [
            (max(p.announced), a)
            for a, p in self.connected.items()
            if p.since is not None and not p.choked and p.announced
        ]
        if newest:
            idx, addr = max(newest)
            f.ask(self.connected[addr], idx)

    def dead(self, now):
        """The channel's own verdict (no video in time...), or the probe is done."""
        return "got its piece" if self.fetch.result else super().dead(now)

    def write_fetch(self):
        f = self.fetch
        if f.peer is None:
            return
        ended, good = f.result or ("not whole in time", None)
        row(
            "pieces",
            time.time(),
            self.t.infohash.hex(),
            hostport(f.peer.addr),
            f.idx,
            f.made,
            good,
            round((f.finished or time.monotonic()) - f.started, 3),
            f.bytes(),
            ended,
        )


async def probe(cid, trackers=None):
    """One channel, opened as for a viewer, until its first piece comes or it
    gets the verdict a viewer would."""
    collect.probing.set(True)
    start = time.monotonic()
    if ih := infohash_of(cid):
        if bytes.fromhex(ih) in swarms:
            return
        try:
            t = await resolve_infohash(ih)
        except (ResolveFailed, ValueError) as e:
            row(
                "verdicts",
                time.time(),
                ih,
                round(time.monotonic() - start, 3),
                str(e)[:MAX_TEXT],
            )
            return
    else:
        t = await asyncio.to_thread(load_source, cid)  # kept: no request (see collect)
    if t.infohash in swarms:  # open for a viewer: what it sees is kept already
        return
    collect.transport(t)
    if trackers:
        t.trackers = list(dict.fromkeys([*t.trackers, *trackers]))
    sw = ProbeSwarm(t)
    verdict = "got its piece"
    try:
        await sw.run()
    except ChannelDead as e:
        verdict = str(e)[:MAX_TEXT]
    sw.write_fetch()
    row(
        "verdicts",
        time.time(),
        t.infohash.hex(),
        round(time.monotonic() - start, 3),
        verdict,
    )


def listed():
    """The listed channels whose transport file is kept: nothing to resolve."""
    return [c for c in resolver.listed() if have_transport(c)]


def probe_targets():
    """One (cid, trackers) per unique infohash among the listed channels,
    combining trackers across content ids that share an infohash so each stream
    is probed once with the union of all its trackers."""
    by_ih = {}
    for cid in listed():
        try:
            t = load_source(cid)
        except Exception:  # noqa: BLE001, S112 - a damaged copy: left out this time
            continue
        collect.transport(t)
        entry = by_ih.get(t.infohash)
        if entry is None:
            by_ih[t.infohash] = (cid, dict.fromkeys(t.trackers))
        else:
            for url in t.trackers:
                entry[1].setdefault(url, None)
    targets = [(cid, tuple(urls)) for cid, urls in by_ih.values()]
    if cfg.collect.include_index and (idx := live_index()):
        for raw_ih in idx:
            if (ih_hex := valid_infohash(raw_ih)) and bytes.fromhex(
                ih_hex
            ) not in by_ih:
                targets.append((f"infohash:{ih_hex}", ()))
    return targets


async def run():
    """Background [collect] runner: periodic probes and tracker scrapes."""
    log.addFilter(collect.quiet)
    try:
        await asyncio.gather(probes(), scrapes())
    finally:
        log.removeFilter(collect.quiet)


async def scrapes():
    """Every scrape_every: each tracker of the listed channels, its channels in
    batches, one batch at a time; the trackers side by side."""

    def group():
        by = {}
        for cid in listed():
            try:
                t = load_source(cid)
            except Exception:  # noqa: BLE001, S112 - a damaged copy: left out this time
                continue
            for url in t.all_trackers(cfg.trackers.extra):
                by.setdefault(url, {})[t.infohash] = None
        if cfg.collect.include_index and (idx := live_index()):
            idx_trackers = list(
                dict.fromkeys([*BOOTSTRAP_TRACKERS, *cfg.trackers.extra])
            )
            for raw_ih in idx:
                if ih_hex := valid_infohash(raw_ih):
                    ih_b = bytes.fromhex(ih_hex)
                    for url in idx_trackers:
                        by.setdefault(url, {})[ih_b] = None
        return by

    async def one(url, infohashes):
        for i in range(0, len(infohashes), SCRAPE_BATCH):
            batch, start, got, counts, error = (
                infohashes[i : i + SCRAPE_BATCH],
                time.time(),
                None,
                None,
                None,
            )
            try:
                got = await scrape_async(url, batch)
                counts = json.dumps({ih.hex(): list(n) for ih, n in got.items()})
            except Exception as e:  # noqa: BLE001 - no answer is data too
                error = repr(e)[:MAX_TEXT]
            # keep asked only when counts didn't cover the whole batch (no error)
            asked = (
                json.dumps([ih.hex() for ih in batch])
                if error is None and got is not None and set(got) != set(batch)
                else None
            )
            row(
                "scrapes",
                start,
                url,
                round(time.time() - start, 3),
                error,
                asked,
                counts,
            )
            await asyncio.sleep(1)  # one packet a second to each tracker at most

    while True:
        start = time.monotonic()
        if collect.active():
            by = await asyncio.to_thread(group)
            await asyncio.gather(*(one(u, list(ihs)) for u, ihs in by.items()))
        await asyncio.sleep(
            max(1.0, start + cfg.collect.scrape_every - time.monotonic())
        )


async def probes():
    """Rounds over the listed channels, one channel every `every / count`
    seconds: a steady trickle, not a burst."""
    loop = asyncio.get_running_loop()
    tasks = set()
    try:
        while True:
            if not collect.active():
                await asyncio.sleep(60)
                continue
            # not before the lists are loaded: a round has the channels it starts with
            targets = (
                await asyncio.to_thread(probe_targets)
                if playlist.loaded or cfg.collect.include_index
                else []
            )
            if not targets:
                await asyncio.sleep(60)
                continue
            random.shuffle(targets)
            start, every = loop.time(), cfg.collect.every
            for i, (cid, trackers) in enumerate(targets):
                await asyncio.sleep(
                    max(0.0, start + i * every / len(targets) - loop.time())
                )
                if not collect.active():
                    break
                # Ace's index as it was then (downloaded at most once per 5 min):
                # otherwise it is only fetched when a channel is opened
                await asyncio.to_thread(live_index)
                task = asyncio.create_task(
                    probe(cid, trackers), context=contextvars.Context()
                )
                tasks.add(task)
                task.add_done_callback(tasks.discard)
                task.add_done_callback(report)
            await asyncio.sleep(max(1.0, start + every - loop.time()))
    finally:
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


def report(task):
    if not task.cancelled() and (e := task.exception()) is not None:
        log.debug("collect: a probe failed: %r", e)
