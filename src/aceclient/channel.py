"""A channel being downloaded and fanned out to its viewers."""

import asyncio
import collections
import logging
import math
import time

from . import collect, stats, status
from .config import cfg
from .connections import good_peers
from .index import describe, live_index, name_of
from .metadata import NoPeerHasIt, infohash_of, resolve_infohash
from .net import addr_of
from .pace import known_paces
from .record import Recorder, wanted
from .resolver import resolver
from .swarm import ChannelDead, Swarm
from .timeline import Timeline
from .transport import (
    ResolveFailed,
    UnknownContentId,
    content_id,
    have_transport,
    load_source,
)
from .ts import KeyframeFinder, Marker

log = logging.getLogger("ace")

KEYFRAME_WAIT = 2.0  # seconds a viewer's start waits for a video keyframe
# bytes looked through for where to start before a viewer gets anything (no
# MPEG-TS in them: give up), and for a keyframe after a jump (none: go on)
MAX_START_BYTES = 1 << 24
MAX_BACKLOG = 1024  # cap on pieces queued per viewer or held in recent


def shared(data, left, piece):
    """What goes out for a piece, as (bytes, view of the piece) when it is what was
    left from the one before and then the piece, as nearly always: the piece is in
    memory anyway, to upload. Else (a repeat left out, a break marked) as it is."""
    if left < len(data) and data[left:] == piece[: len(data) - left]:
        return data[:left], piece[: len(data) - left]
    return (data,)


class Output:
    """Fan-out of the stream to consumers; each one starts on an MPEG-TS packet boundary.

    The last stream.start_behind seconds are kept, so a viewer who joins a channel
    already open (or Dispatcharr reconnecting) starts with the same cushion as the
    first one, instead of right at the live edge where any delay is a stall."""

    def __init__(self, name="", infohash=None, secs=None):
        self.name = name  # for the log
        self.secs = secs or (lambda: 1.0)  # seconds per piece
        self.queues = {}  # viewer's queue -> the timeout that cuts it loose (drop)
        self.closed = False  # once True, viewers arriving are turned away at once
        self.recent = (
            collections.deque()
        )  # last start_behind seconds sent: see shared()
        self.recorder = None  # the channel's recording, if any
        self.infohash = infohash  # the channel's, for [collect]
        s = cfg.stream
        self.fresh, self.fresh_at = 0, None  # timeline.fresh, when it last grew
        self.repeating = False  # data arrived since fresh_at with no new frames
        self.stale_at = None  # when that data last arrived
        self.repeats = 0  # normal (same-clock) repeats seen
        self.remux_repeats = 0  # shifted-clock (remux) repeats seen
        self.repeat_secs = 0.0  # total seconds repeated
        self.timeline = Timeline(
            skip_repeats=s.skip_repeats,
            jump_wait=MAX_START_BYTES,
        )
        self.marker = Marker()
        # until the recording's out.ts starts: where a viewer does (see start)
        self.rec_start = KeyframeFinder()

    def jumped(self):
        self.timeline.jumped()

    def __call__(self, piece):
        left = len(self.timeline.rest)
        data, events = self.timeline.feed(bytes(piece))
        data = self.marker.feed(data, self.timeline.take_breaks(), self.timeline.pids)
        if self.recorder:
            self.record(data)
        if self.timeline.fresh != self.fresh:
            self.fresh, self.fresh_at, self.repeating = (
                self.timeline.fresh,
                time.monotonic(),
                False,
            )
        elif self.fresh_at is not None:
            self.repeating, self.stale_at = True, time.monotonic()
        repeats = iter(self.timeline.last_repeats)
        for event, secs in events:
            if self.infohash:
                collect.output_event(self.infohash, event, secs)
            if event in ("repeat", "repeat shown"):
                from_prelude, shift = next(repeats, (False, 0.0))
                if shift:
                    self.remux_repeats += 1
                else:
                    self.repeats += 1
                self.repeat_secs += secs
                lead = (
                    "the stream reached %.1fs it had already sent"
                    if from_prelude
                    else "the emitter re-sent %.1fs it had already sent"
                )
                kind = f" (remux, clock shifted {shift:+.1f}s)" if shift else ""
                tail = (
                    ": left out"
                    if event == "repeat"
                    else ": passed on (stream.skip_repeats = false)"
                )
                log.warning("%s: " + lead + "%s%s", self.name, secs, kind, tail)
            elif event == "back":
                log.warning(
                    "%s: the video timestamps went back %.1fs, to frames not seen "
                    "before",
                    self.name,
                    -secs,
                )
            elif event == "overshot":
                log.warning(
                    "%s: after the emitter's repeat, the video goes on %.1fs "
                    "further than where it was: the emitter left that much out",
                    self.name,
                    secs,
                )
            elif event == "ahead":
                log.info("%s: the video timestamps jumped %.1fs ahead", self.name, secs)
            elif event == "apart":
                log.warning(
                    "%s: the stream's audio is %.1fs %s its video",
                    self.name,
                    abs(secs),
                    "ahead of" if secs > 0 else "behind",
                )
            else:
                log.warning("%s: audio and video together again", self.name)
        if not data:
            return
        cap = self.backlog()
        keep = min(cap, max(1, math.ceil(cfg.stream.start_behind / self.secs())))
        parts = shared(data, left, memoryview(piece))
        self.recent.append(parts)
        while len(self.recent) > keep:
            self.recent.popleft()
        for q in list(self.queues):
            # a viewer may read nothing for a while: paused, or playing what it
            # holds (mpv did for 45 s when the stream's clock went back, measured
            # in Dec 2026). One that vanished looks the same, and would keep the
            # channel open for nobody: how far behind it is ends both
            if q.qsize() >= cap:
                behind = q.qsize() * self.secs()
                self.drop(q, f"the player fell {behind:.0f}s of video behind")
            else:
                q.put_nowait(parts)

    def record(self, data):
        if (f := self.rec_start) is not None:
            if (at := f.feed(data)) is None and len(f.buf) <= MAX_START_BYTES:
                return
            data, self.rec_start = (
                bytes(f.buf[at if at is not None else f.first_sync() or 0 :]),
                None,
            )
        if data:
            self.recorder.out(data)

    def backlog(self):
        """Pieces a viewer may have waiting: stream.viewer_backlog seconds of them (capped)."""
        return min(
            MAX_BACKLOG, max(2, math.ceil(cfg.stream.viewer_backlog / self.secs()))
        )

    def waiting(self):
        """Pieces the viewer furthest behind has still to be sent."""
        return max((q.qsize() for q in self.queues), default=0)

    def join(self, q, cut=None):
        if self.closed:
            raise ConnectionError("stream ended")
        self.queues[q] = cut

    def leave(self, q):
        self.queues.pop(q, None)

    def repeating_for(self, now):
        """Seconds the stream has gone out with only frames already sent: up to
        when that data last came, so a stream that just stops (the tail of a
        frame was its last data) is no video, not a repeat."""
        return self.stale_at - self.fresh_at if self.repeating else 0.0

    def drop(self, q, why):
        """Cut a viewer loose, even while it is blocked sending to its player."""
        if cut := self.queues.pop(q, None):
            cut.reschedule(0)
        while not q.empty():
            q.get_nowait()
        q.put_nowait(ConnectionError(why))

    def close(self):  # stream is over: disconnect every consumer, and any later one
        for q in list(self.queues):
            self.drop(q, "stream ended")
        self.closed = True
        self.recent.clear()  # up to 30 s of video (see Swarm.run)

    @staticmethod
    async def start(get):
        """The first data a viewer gets: from the PAT before a video keyframe, so
        its player shows a picture at once instead of decoding nothing until the
        next one. Without a keyframe within stream.keyframe_wait of the first data, from
        the first TS packet, as before."""
        finder, deadline = KeyframeFinder(), None
        while True:
            left = None if deadline is None else deadline - time.monotonic()
            try:
                if left is None:
                    data = b"".join(await get())
                    deadline = time.monotonic() + KEYFRAME_WAIT
                elif left > 0:
                    data = b"".join(await asyncio.wait_for(get(), left))
                else:
                    data = b""
            except TimeoutError:
                data = b""
            if (start := finder.feed(data)) is not None:
                return bytes(finder.buf[start:])
            full = len(finder.buf) > MAX_START_BYTES
            if full or time.monotonic() >= deadline:
                if (start := finder.first_sync()) is not None:
                    return bytes(finder.buf[start:])
                if full:
                    raise ValueError("no MPEG-TS sync in stream")
                deadline = None  # no TS sync yet either: keep reading

    async def consume(self, send):
        q = asyncio.Queue()

        async def get():
            parts = await q.get()
            if isinstance(parts, ConnectionError):
                raise parts
            return parts

        try:
            async with asyncio.timeout(None) as cut:  # only drop() makes it expire
                self.join(q, cut)
                for parts in list(self.recent)[-(self.backlog() - 1) :]:
                    q.put_nowait(parts)
                await send(await self.start(get))
                while True:
                    for data in await get():
                        await send(data)
        except TimeoutError:
            if not cut.expired():
                raise
            raise q.get_nowait() from None  # why, left there by drop()
        finally:
            self.leave(q)


def parse_peers(peers):
    return [addr_of(x) for x in peers]


class Channel:
    """One live stream being downloaded, shared by all its viewers."""

    def __init__(self, t, index):
        # what this channel logs, and its tasks, is kept for /live too
        self.record, context = status.opened(t)
        context.run(self.start, t, index)

    def start(self, t, index):
        self.t, self.out = t, Output(t.content_id[:8], infohash=t.infohash)
        log.warning(
            "%s  content_id=%s infohash=%s piece=%d bitrate=%d trackers=%s",
            t.name,
            t.content_id,
            t.infohash.hex(),
            t.piece_len,
            t.bitrate,
            t.trackers,
        )
        log.warning("%s: %s", t.content_id[:8], describe(index, t.infohash))
        self.swarm = swarm = Swarm(t, parse_peers(cfg.peers.extra), self.out)
        if wanted(t.content_id):
            self.record.recorder = swarm.recorder = self.out.recorder = Recorder(t)
        self.out.secs = swarm.pace.secs
        self.record.swarm, self.record.out = swarm, self.out
        self.task = asyncio.create_task(swarm.run())
        self.task.add_done_callback(self.ended)

    def ended(self, task):
        end = "closed: no viewers left"
        if not task.cancelled():
            log.warning("channel %s ended: %s", self.t.content_id, task.exception())
            end = f"ended: {task.exception()}"
        sw = self.record.swarm
        video = sw and sw.video_at and sw.video_at - sw.opened_at
        summary = self.summary(video, end)
        collect.channel(self.t, self.record.opened, video, end, summary)
        self.record.close(end, summary)
        self.out.close()

    def summary(self, video, end):
        """How this session went, as it ends: for its recording (summary.json)
        and [collect]."""
        sw, out, opened = self.record.swarm, self.record.out, self.record.opened
        now, wall = time.monotonic(), time.time()
        got, sent = (sw.pieces.received, sw.upload.uploaded) if sw else (0, 0)
        stalls, stall_secs = sw.stalls.totals(now) if sw else (0, 0.0)
        return {
            "opened": opened,
            "closed": wall,
            "secs": round(max(0.0, now - sw.opened_at if sw else wall - opened), 1),
            "video_after": None if video is None else round(video, 3),
            "end": end,
            "got": got,  # bytes, and so is sent
            "sent": sent,
            "ratio": round(sent / got, 3) if got > 0 else None,
            "top_down_rate": sw.top_rate if sw else 0,  # bytes/s, as top_up_rate
            "top_up_rate": sw.upload.top_rate if sw else 0,
            "stalls": stalls,
            "stall_secs": round(stall_secs, 1),
            "repeats": getattr(out, "repeats", 0),
            "remux_repeats": getattr(out, "remux_repeats", 0),
            "repeat_secs": round(getattr(out, "repeat_secs", 0.0), 1),
        }

    def also(self, t):
        """Another content id for the same stream: its transport file differs
        only in what the infohash leaves out (categories, trackers...), so it is
        the same swarm, and its viewers share this channel."""
        if extra := getattr(t, "trackers", None):
            self.t.trackers = list(
                dict.fromkeys([*getattr(self.t, "trackers", ()), *extra])
            )
        if t.content_id not in self.record.ids:
            self.record.ids.append(t.content_id)
            log.info(
                "%s: %s is the same stream (the same infohash): shared",
                self.t.content_id[:8],
                t.content_id[:8],
            )

    @classmethod
    async def open(cls, source, require_listed=False, open_one=None):
        """The channel of `source`: `open_one(infohash)`, an open channel of the
        same stream, if it gives one (see also), else a new one."""
        if ih := infohash_of(source):
            if open_one and (chan := open_one(bytes.fromhex(ih))):
                return chan
            try:
                t, index, *_ = await asyncio.gather(
                    resolve_infohash(ih, parse_peers(cfg.peers.extra)),
                    asyncio.to_thread(live_index),
                    asyncio.to_thread(good_peers),
                    asyncio.to_thread(known_paces),
                    asyncio.to_thread(stats.load),
                )
            except ResolveFailed as e:
                # Another viewer may have opened this stream by content id
                # while we waited for metadata. Share it and keep its live card.
                if isinstance(e, NoPeerHasIt):
                    index = await asyncio.to_thread(live_index)
                if open_one and (chan := open_one(bytes.fromhex(ih))):
                    return chan
                if not isinstance(e, NoPeerHasIt):
                    raise
                # no transport, so no channel: its card says so, as a dead one's,
                # under the name Ace's index gives it, or gave it
                answered, asked, listed = e.trackers
                asked = f"trackers: {answered} of {asked} answered, {listed} peers"
                events = [
                    ("INFO", asked + " listed"),
                    ("WARNING", describe(index, bytes.fromhex(ih))),
                    ("WARNING", "no peer gave its transport file: no channel"),
                ]
                status.failed(
                    ih, name_of(ih) or f"infohash:{ih}", f"ended: {e}", events
                )
                raise ChannelDead(str(e)) from e
        else:
            # what the lists learnt of this id counts here too: one no server knows
            # isn't asked about again yet, nor are servers that asked us to wait
            cid = content_id(source)
            if cid and await asyncio.to_thread(resolver.is_unknown, cid):
                raise ChannelDead(f"content id {cid}: no server knew it lately")
            # kept already: opening it asks the servers nothing, so it says nothing
            # of whether they answer
            cached = bool(cid and await asyncio.to_thread(have_transport, cid))
            wait = resolver.down_until - time.monotonic()
            if cid and wait > 0 and not cached:
                raise ResolveFailed(
                    f"content id {cid}: resolving paused for {wait:.0f}s"
                )
            # preload peers.json, paces.json and stats.json off the event loop while
            # resolving, so Swarm.__init__ never blocks on a slow (9p) state directory
            try:
                t, index, *_ = await asyncio.gather(
                    asyncio.to_thread(load_source, source),
                    asyncio.to_thread(live_index),
                    asyncio.to_thread(good_peers),
                    asyncio.to_thread(known_paces),
                    asyncio.to_thread(stats.load),
                )
            except (UnknownContentId, ValueError) as e:  # or not a live stream
                if cid:
                    # "unknown" is always the servers' own answer
                    if isinstance(e, UnknownContentId) or not cached:
                        resolver.answered()
                    resolver.mark_unknown(cid)
                raise
            except ResolveFailed as e:
                resolver.outage(e)
                raise
            if cid and not cached:
                resolver.answered()
        if require_listed and index is not None and t.infohash.hex() not in index:
            raise ChannelDead(f"{t.name.strip()}: not in Ace's index of live channels")
        if open_one and (chan := open_one(t.infohash)):
            chan.also(t)
            return chan
        if extra := await asyncio.to_thread(resolver.trackers_for, t.infohash.hex()):
            t.trackers = list(dict.fromkeys([*getattr(t, "trackers", ()), *extra]))
        # Re-check after the final await: a concurrent open for another content id
        # of the same infohash may have created the channel while we fetched trackers
        if open_one and (chan := open_one(t.infohash)):
            chan.also(t)
            return chan
        return cls(t, index)
