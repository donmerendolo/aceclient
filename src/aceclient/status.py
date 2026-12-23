"""What the open channels are doing, for the /status page, and what they have done
since stats.json began, for /stats.

Each channel's tasks run with `current` set to its Record, so whatever they log
(the swarm, its peers, the output) is kept with that channel too, with no need
to tell one channel's lines from another's afterwards. The live figures come
from the swarm itself (Swarm.status)."""

import collections
import contextvars
import logging
import secrets
import threading
import time
import types

from . import config, stats, web
from .listen import listener
from .net import hostport

# /status: log lines kept per channel, closed channels still shown, how often
# the page refreshes, and how long a peer that left stays listed, dimmed (the
# rows below don't move at once, and you see who left), in seconds
EVENTS = 200
CLOSED = 10
REFRESH = 2.0
GONE = 30.0
STATS_REFRESH = 10.0  # how often /stats does: totals change slowly

# log lines are numbered across channels, so the page asks only for the ones after
# the last it has; BOOT tells it the numbers started again
BOOT = secrets.token_hex(4)
_seq = 0
_lock = threading.Lock()  # lines also come from worker threads

current = contextvars.ContextVar("channel", default=None)
records = {}  # content id -> Record: the open channels and the last closed ones


class Record:
    def __init__(self, t):
        self.cid, self.name = t.content_id, t.name.strip()
        self.ids = [t.content_id]  # and any other content id of the same stream
        # the stream's identity: an id may be this too (opened by infohash, dead)
        self.infohash = ih.hex() if (ih := getattr(t, "infohash", None)) else None
        self.opened, self.closed, self.end = time.time(), None, None
        self.opened_seq = _seq  # the page has none of its lines from before this
        self.events = collections.deque(maxlen=EVENTS)
        self.swarm = self.out = None  # set once they exist
        self.recorder = None  # its recording (record.Recorder), if asked for
        self.last = {}  # its figures when it closed: still shown, greyed out

    def add_event(self, at, level, text):
        global _seq
        with _lock:  # numbered and kept at once: view() can't see one without the other
            _seq += 1
            self.events.append((_seq, at, level, text))

    def close(self, end, summary=None):
        """summary: how the session went, for its recording (Channel.summary)."""
        self.last = self.figures(time.monotonic())
        self.closed, self.end = time.time(), end
        if self.recorder:
            self.recorder.close(summary)
        self.swarm = self.out = self.recorder = None  # their memory goes with them
        closed = sorted(
            (r for r in records.values() if r.closed), key=lambda r: r.closed
        )
        for r in closed[: max(0, len(closed) - CLOSED)]:
            del records[r.cid]

    def view(self, now, after=None):
        delta = after is not None and self.opened_seq < after
        with _lock:
            events = [e for e in self.events if not delta or e[0] > after]
        d = {
            "id": self.cid,
            "ids": self.ids,
            "infohash": self.infohash,
            "name": self.name,
            "opened": self.opened,
            "closed": self.closed,
            "end": self.end,
            "events": [
                {"seq": seq, "at": at, "level": level, "text": text}
                for seq, at, level, text in events  # oldest first
            ],
            "events_delta": delta,
        }
        return d | (self.last if self.closed else self.figures(now))

    def figures(self, now):
        """How it is going: the swarm's figures and the output's."""
        d = self.swarm.status(now) if self.swarm else {}
        if self.out:
            d["viewers"] = len(self.out.queues)
            d["repeats"] = getattr(self.out, "repeats", 0)
            d["remux_repeats"] = getattr(self.out, "remux_repeats", 0)
            d["repeat_secs"] = round(getattr(self.out, "repeat_secs", 0.0), 1)
        return d


def same_stream(a, b):
    return a.cid == b.cid or (a.infohash is not None and a.infohash == b.infohash)


def opened(t):
    """A channel opens: (its Record, a context for its tasks). What runs in that
    context, and the tasks started from it, log into the Record; whoever opened
    the channel (the HTTP server...) keeps its own context."""
    record = Record(t)
    # its card from last time, maybe under another id of the same stream: a
    # content id, or the infohash if nobody gave its transport file then
    old = next((r for r in records.values() if same_stream(r, record)), None)
    if old:
        del records[old.cid]
    records[t.content_id] = record
    if old:  # reopened: what happened last time is still worth seeing
        record.events.extend(old.events)
    context = contextvars.copy_context()
    context.run(current.set, record)
    return record, context


def failed(ih, name, end, events=()):
    """A channel that never opened (no transport to open it with): a closed
    card that says why, with what happened, as (level, line)."""
    t = types.SimpleNamespace(content_id=ih, name=name, infohash=bytes.fromhex(ih))
    record, _ = opened(t)
    now = time.time()
    for level, text in events:
        record.add_event(now, level, text)
    record.close(end)


class Capture(logging.Handler):
    """Keeps each channel's log lines (info and up) with its Record, and all of
    them in its recording, if it is being recorded."""

    for_status = True  # its level is not log.level (see config.apply)

    def emit(self, record):
        if (r := current.get()) is None:
            return
        if record.levelno >= logging.INFO:
            r.add_event(record.created, record.levelname, record.getMessage())
        if r.recorder:
            r.recorder.line(record)


capture = Capture(logging.DEBUG)


def shared_view(refresh):
    """What both pages show in their header, and when to ask again."""
    announced = (
        hostport((listener.public_ip, listener.port))
        if listener.public_ip and listener.port
        else None
    )
    return {
        "now": time.time(),  # the page tells old from new by this clock, not its own
        "refresh": refresh,
        "announced": announced,
        "warnings": config.status_warnings(),
    }


def view(after=None, boot=None):
    """after, boot: `seq` and `boot` of the page's last answer, to get only the log
    lines since then. All of them without it, or if aceclient restarted."""
    if boot != BOOT:
        after = None
    seq = _seq  # before reading any channel: a line logged meanwhile comes again
    now = time.monotonic()
    # the open ones, the newest first, then the closed ones, the latest first
    rs = sorted(
        records.values(),
        key=lambda r: (r.closed is not None, -(r.closed or r.opened)),
    )
    return shared_view(REFRESH) | {
        "gone_for": GONE,
        "boot": BOOT,
        "seq": seq,
        "channels": [r.view(now, after) for r in rs],
    }


def stats_view():
    """The stats kept, of all channels together and of each: up to now for the open
    ones, but written to disk only when they always are."""
    now, live = time.monotonic(), [r for r in records.values() if r.closed is None]
    for r in live:
        if hasattr(r.swarm, "sync_stats"):
            r.swarm.sync_stats(now, save=False)
    open_ihs = {r.infohash for r in live if r.infohash}
    channels = [c | {"open": c["infohash"] in open_ihs} for c in stats.channels()]
    return shared_view(STATS_REFRESH) | {"totals": stats.totals(), "channels": channels}


def page():
    """The /status page itself."""
    return web.render("status")
