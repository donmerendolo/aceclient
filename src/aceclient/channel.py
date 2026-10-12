"""A channel being downloaded and fanned out to its viewers."""

import asyncio
import collections
import logging
import time

from .config import cfg
from .index import describe, live_index
from .swarm import ChannelDead, Swarm
from .transport import load_source

log = logging.getLogger("ace")


class Output:
    """Fan-out of the stream to consumers; each one starts on an MPEG-TS packet boundary.

    The last stream.start_behind seconds are kept, so a viewer who joins a channel
    already open (or Dispatcharr reconnecting) starts with the same cushion as the
    first one, instead of right at the live edge where any delay is a stall."""

    def __init__(self):
        self.queues = set()
        self.recent = collections.deque()  # (when, data) sent in the last seconds

    def __call__(self, data):
        now = time.monotonic()
        self.recent.append((now, data))
        while now - self.recent[0][0] > cfg.stream.start_behind:
            self.recent.popleft()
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
        q = asyncio.Queue(cfg.stream.output_backlog)
        for _, data in list(self.recent)[-(q.maxsize - 1) :]:
            q.put_nowait(data)
        self.queues.add(q)

        async def get():
            data = await q.get()
            if data is None:
                raise ConnectionError("dropped (too slow or stream ended)")
            return data

        try:
            buf, sync = b"", -1
            while sync < 0:  # start at the first packet boundary: 0x47 every 188 bytes
                i = max(0, len(buf) - 376)  # only look at what's new
                buf += await get()
                while (i := buf.find(b"\x47", i)) >= 0 and i + 376 < len(buf):
                    if buf[i + 188] == buf[i + 376] == 0x47:
                        sync = i
                        break
                    i += 1
                if sync < 0 and len(buf) > 1 << 22:
                    raise ValueError("no MPEG-TS sync in stream")
            await send(buf[sync:])
            while True:
                await send(await get())
        finally:
            self.queues.discard(q)


def parse_peers(peers):
    return [(h, int(p)) for h, p in (x.rsplit(":", 1) for x in peers)]


class Channel:
    """One live stream being downloaded, shared by all its viewers."""

    def __init__(self, t, index):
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
        log.warning("%s: %s", t.content_id[:8], describe(index, t.infohash))
        swarm = Swarm(t, parse_peers(cfg.peers.extra), self.out)
        self.task = asyncio.create_task(swarm.run())
        self.task.add_done_callback(self.ended)

    def ended(self, task):
        if not task.cancelled():
            log.warning("channel %s ended: %s", self.t.content_id, task.exception())
        self.out.close()

    @classmethod
    async def open(cls, source, require_listed=False):
        # the index is downloaded alongside the transport file (or comes from the
        # cache), so looking the channel up costs no extra wait
        t, index = await asyncio.gather(
            asyncio.to_thread(load_source, source), asyncio.to_thread(live_index)
        )
        if require_listed and index is not None and t.infohash.hex() not in index:
            raise ChannelDead(f"{t.name.strip()}: not in Ace's index of live channels")
        return cls(t, index)
