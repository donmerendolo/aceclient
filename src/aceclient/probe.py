"""The probes of [collect] (docs/servidor.md): each listed channel opened as for
a viewer, with a channel's own swarm, but asking for one piece only, the newest a
peer announced, to see that it is the channel's video. Kept: what each peer
said, that piece's checks, and the verdict a viewer would have got."""

import asyncio
import json
import struct
import time

from . import collect
from .bencode import bdecode
from .channel import Output
from .collect import MAX_TEXT, row
from .listen import swarms
from .net import hostport
from .peer import MAX_BITFIELD, Peer
from .swarm import ChannelDead, Swarm
from .transport import load_source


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
                # bound as peer.py does: a 2 MB message holds 16 million bits
                if count <= len(bits) * 8 and count <= MAX_BITFIELD:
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


class Quiet(Peer):
    """A probe's peer: asks for nothing itself, and leaves a row saying what it
    said once it is gone."""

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
            h = self.swarm.recorder.heard.get(self.addr, Heard())
            row(
                "probes",
                time.time(),
                self.swarm.t.infohash.hex(),
                hostport(self.addr),
                round(time.monotonic() - start, 3),
                ended,
                json.dumps(h.handshake),
                json.dumps(h.bitfield),
                json.dumps(h.have),
                json.dumps(h.myinfo),
                json.dumps(h.last_piece),
                json.dumps({hex(k): n for k, n in h.counts.items()}),
            )


class ProbeSwarm(Swarm):
    """A channel's own swarm, so it connects as a viewer's would: the same peers
    (remembered ones, PEX first, incoming ones), limits, retries and deadline.
    But it asks for nothing but its Fetch's one piece, and plays nothing."""

    peer_class = Quiet

    def __init__(self, t):
        super().__init__(t, [], Output(t.content_id[:8]))
        self.recorder = Ear()
        self.fetch = Fetch(t)
        self.pieces.got_chunk = self.fetch.got_chunk  # what peers deliver goes there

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
            (h.have["hi"], a)
            for a, h in self.recorder.heard.items()
            if h.have["n"]
            and (p := self.connected.get(a)) is not None
            and p.since is not None
            and not p.choked
        ]
        if newest:
            idx, addr = max(newest)
            f.parts = {}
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


async def probe(cid):
    """One channel, opened as for a viewer, until its first piece comes or it
    gets the verdict a viewer would."""
    collect.probing.set(True)
    t = await asyncio.to_thread(load_source, cid)  # kept: no request (see collect)
    if t.infohash in swarms:  # open for a viewer: what it sees is kept already
        return
    collect.transport(t)
    sw, start = ProbeSwarm(t), time.monotonic()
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
