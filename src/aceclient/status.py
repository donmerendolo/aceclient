"""What the open channels are doing, for the /status page.

Each channel's tasks run with `current` set to its Record, so whatever they log
(the swarm, its peers, the output) is kept with that channel too, with no need
to tell one channel's lines from another's afterwards. The live figures come
from the swarm itself (Swarm.status)."""

import collections
import contextvars
import functools
import logging
import time
import types
from importlib import resources

from . import config

# /status: log lines kept per channel, closed channels still shown, how often
# the page refreshes, and how long a peer that left stays listed, dimmed (the
# rows below don't move at once, and you see who left), in seconds
EVENTS = 200
CLOSED = 10
REFRESH = 1.0
GONE = 30.0

current = contextvars.ContextVar("channel", default=None)
records = {}  # content id -> Record: the open channels and the last closed ones


class Record:
    def __init__(self, t):
        self.cid, self.name = t.content_id, t.name.strip()
        self.ids = [t.content_id]  # and any other content id of the same stream
        self.opened, self.closed, self.end = time.time(), None, None
        self.events = collections.deque(maxlen=EVENTS)
        self.swarm = self.out = None  # set once they exist
        self.recorder = None  # its recording (record.Recorder), if asked for
        self.last = {}  # its figures when it closed: still shown, greyed out

    def close(self, end):
        self.last = self.figures(time.monotonic())
        self.closed, self.end = time.time(), end
        if self.recorder:
            self.recorder.close()
        self.swarm = self.out = self.recorder = None  # their memory goes with them
        closed = sorted(
            (r for r in records.values() if r.closed), key=lambda r: r.closed
        )
        for r in closed[: max(0, len(closed) - CLOSED)]:
            del records[r.cid]

    def view(self, now):
        d = {
            "id": self.cid,
            "ids": self.ids,
            "name": self.name,
            "opened": self.opened,
            "closed": self.closed,
            "end": self.end,
            "events": [
                {"at": at, "level": level, "text": text}
                for at, level, text in self.events  # oldest first
            ],
        }
        return d | (self.last if self.closed else self.figures(now))

    def figures(self, now):
        """How it is going: the swarm's figures and the output's."""
        d = self.swarm.status(now) if self.swarm else {}
        if self.out:
            d["viewers"] = len(self.out.queues)
            d["repeating_for"] = round(self.out.repeating_for(now), 1)
        return d


def opened(t):
    """A channel opens: (its Record, a context for its tasks). What runs in that
    context, and the tasks started from it, log into the Record; whoever opened
    the channel (the HTTP server...) keeps its own context."""
    old = records.pop(t.content_id, None)
    record = records[t.content_id] = Record(t)
    if old:  # reopened: what happened last time is still worth seeing
        record.events.extend(old.events)
    context = contextvars.copy_context()
    context.run(current.set, record)
    return record, context


def failed(cid, name, end, events=()):
    """A channel that never opened (no transport to open it with): a closed
    card that says why, with what happened, as (level, line)."""
    record, _ = opened(types.SimpleNamespace(content_id=cid, name=name))
    now = time.time()
    record.events.extend((now, level, text) for level, text in events)
    record.close(end)


class Capture(logging.Handler):
    """Keeps each channel's log lines (info and up) with its Record, and all of
    them in its recording, if it is being recorded."""

    for_status = True  # its level is not log.level (see config.apply)

    def emit(self, record):
        if (r := current.get()) is None:
            return
        if record.levelno >= logging.INFO:
            r.events.append((record.created, record.levelname, record.getMessage()))
        if r.recorder:
            r.recorder.line(record)


capture = Capture(logging.DEBUG)


def view():
    now = time.monotonic()
    # the open ones, the newest first, then the closed ones, the latest first
    rs = sorted(
        records.values(),
        key=lambda r: (r.closed is not None, -(r.closed or r.opened)),
    )
    return {
        "now": time.time(),  # the page tells old from new by this clock, not its own
        "refresh": REFRESH,
        "gone_for": GONE,
        "warnings": config.status_warnings(),
        "channels": [r.view(now) for r in rs],
    }


@functools.cache
def page():
    """The page itself (status.html, next to this module)."""
    return resources.files(__package__).joinpath("status.html").read_text("utf-8")
