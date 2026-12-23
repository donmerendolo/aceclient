"""What aceclient has downloaded, uploaded and seen, in all and per channel, kept
across restarts in stats.json."""

import copy
import datetime
import json
import logging
import re
import threading
import time

from .config import state_path
from .writer import keep

log = logging.getLogger("ace")

MAX_CHANNELS = 10_000  # channels stats.json keeps; the longest unused one goes
TOP_UP_DAYS = 7  # UTC days, today's included, whose top upload rate counts
MAX_PEAK_CHANNELS = 32  # channels kept of an all-time peak, the fastest ones
MAX_NAME = 200  # characters kept of a channel's name: whoever made it chose it
SAVE_EVERY = 30.0  # seconds between the saves while channels are open, all together
MAX_NUMBER = 1e18  # past it, a number read from the file is a broken one

INTS = ("got", "sent", "opens", "stalls", "repeats", "remux_repeats")
SECS = ("secs", "stall_secs", "repeat_secs")
FLOATS = (*SECS, "last_seen")  # of a channel; in all, INTS and SECS
# what Session.sync() is told, in its order: totals since the channel opened
SYNCED = (
    "got",
    "sent",
    "secs",
    "stalls",
    "stall_secs",
    "repeats",
    "remux_repeats",
    "repeat_secs",
)

_store = None  # Store, loaded on first use
_store_lock = threading.Lock()


def _number(v, kind):
    """A number read from the file, or 0 if it can't be one of ours."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return kind(0)
    return kind(v) if 0 <= v <= MAX_NUMBER else kind(0)  # NaN isn't either


def _is_day(text):
    try:
        return datetime.date.fromisoformat(text).isoformat() == text
    except ValueError:
        return False


def _dict(v):
    return v if isinstance(v, dict) else {}


def _infohash(v):
    return isinstance(v, str) and re.fullmatch("[0-9a-f]{40}", v) is not None


def _name(v):
    return v[:MAX_NAME] if isinstance(v, str) else ""


def _fastest(channels):
    """What an all-time peak keeps of its channels."""
    return sorted(channels, key=lambda c: -c["rate"])[:MAX_PEAK_CHANNELS]


def _peak(v):
    """An all-time peak read from the file, or None if it can't be one of ours.
    Its channels that make no sense are left out; one without any isn't ours."""
    v = _dict(v)
    rate, at = _number(v.get("rate"), int), _number(v.get("at"), float)
    channels = v.get("channels")
    if not rate or not at or not isinstance(channels, list):
        return None
    channels = _fastest(
        {"infohash": c["infohash"], "name": _name(c.get("name")), "rate": r}
        for c in channels
        if isinstance(c, dict)
        and _infohash(c.get("infohash"))
        and (r := _number(c.get("rate"), int))
    )
    return {"rate": rate, "at": at, "channels": channels} if channels else None


class Store:
    """The contents of stats.json; what isn't valid in `data` is left out."""

    def __init__(self, data):
        self.dirty = False
        self.readonly = False  # stats.json is there but can't be read: left as it is
        self.saved_at = -1e9  # monotonic
        self.since = _number(data.get("since"), float) or time.time()
        for k in INTS:
            setattr(self, k, _number(data.get(k), int))
        for k in SECS:
            setattr(self, k, _number(data.get(k), float))
        self.peak_up = _peak(data.get("peak_up"))  # all channels together, ever
        self.peak_down = _peak(data.get("peak_down"))
        self.top_up_days = {  # UTC day -> top upload rate, bytes/s
            day: top
            for day, v in _dict(data.get("top_up_days")).items()
            if _is_day(day) and (top := _number(v, int))
        }
        self.prune(time.time())
        self.channels = {}  # infohash hex -> its stats, the last updated goes last
        for ih, c in _dict(data.get("channels")).items():
            if _infohash(ih) and isinstance(c, dict):
                self.channels[ih] = (
                    {"name": _name(c.get("name"))}
                    | {k: _number(c.get(k), int) for k in INTS}
                    | {k: _number(c.get(k), float) for k in FLOATS}
                )
        self.trim()

    def trim(self):
        while len(self.channels) > MAX_CHANNELS:
            del self.channels[next(iter(self.channels))]

    def prune(self, now):
        """Forget the days too old to count, and any after today (the clock was
        wrong then: they would count for ever); today, as in top_up_days."""
        today = datetime.datetime.fromtimestamp(now, datetime.UTC).date()
        first = (today - datetime.timedelta(days=TOP_UP_DAYS - 1)).isoformat()
        last = today.isoformat()
        for day in [d for d in self.top_up_days if not first <= d <= last]:
            del self.top_up_days[day]
        return last

    def touch(self, ih, now):
        """A channel's stats, to be updated: new if it had none."""
        c = self.channels.pop(ih, None) or (
            {"name": ""} | dict.fromkeys(INTS, 0) | dict.fromkeys(FLOATS, 0.0)
        )
        c["last_seen"] = now
        self.channels[ih] = c
        self.trim()
        self.dirty = True
        return c

    def totals(self):
        """What is kept of all channels together, not changed by later updates."""
        return {
            "since": self.since,
            **{k: getattr(self, k) for k in (*INTS, *SECS)},
            "peak_up": copy.deepcopy(self.peak_up),
            "peak_down": copy.deepcopy(self.peak_down),
        }

    def snapshot(self):
        """What goes in stats.json, not changed by later updates."""
        return {
            **self.totals(),
            "top_up_days": dict(self.top_up_days),
            "channels": {ih: dict(c) for ih, c in self.channels.items()},
        }


def load():
    """The stats, read from stats.json the first time (off the event loop: see
    Channel.open and serve_http)."""
    global _store
    if _store is not None:
        return _store
    with _store_lock:
        if _store is None:
            loaded, readonly = {}, False
            if path := state_path("stats.json"):
                try:
                    with open(path, encoding="utf-8") as f:
                        data = json.load(f)
                    if not isinstance(data, dict):
                        raise TypeError("expected a JSON object")
                    loaded = data
                except FileNotFoundError:
                    pass
                except (OSError, ValueError, TypeError, RecursionError) as e:
                    log.warning("ignoring %s: %r (not overwriting it)", path, e)
                    readonly = True
            store = Store(loaded)
            store.readonly = readonly
            _store = store
    return _store


def save(force=True):
    """Write stats.json, if there is anything new, in the state thread; without
    force, only if SAVE_EVERY has gone by since the last time."""
    store, now = load(), time.monotonic()
    if not store.dirty or store.readonly:
        return
    if not force and now - store.saved_at < SAVE_EVERY:
        return
    if path := state_path("stats.json"):
        snap = store.snapshot()
        # to JSON in the thread: with many channels it would hold up the event loop
        if keep(path, lambda: json.dumps(snap).encode(), "channel stats"):
            store.dirty, store.saved_at = False, now


def top_up_rate(now=None):
    """The top upload rate of the last TOP_UP_DAYS days, in bytes/s."""
    store = load()
    store.prune(time.time() if now is None else now)
    return max(store.top_up_days.values(), default=0)


def note_upload_rate(rate_bps, now=None):
    """An upload rate reached today, in bytes/s."""
    if rate_bps <= 0:
        return
    store = load()
    today = store.prune(time.time() if now is None else now)
    if int(rate_bps) > store.top_up_days.get(today, 0):
        store.top_up_days[today] = int(rate_bps)
        store.dirty = True


def note_rates(up_channels, down_channels, now=None):
    """What the open channels upload and download now: (infohash hex, name,
    bytes/s) of each. Kept if all together they beat the all-time peak."""
    store, now = load(), time.time() if now is None else now
    for key, rates in (("peak_up", up_channels), ("peak_down", down_channels)):
        channels = [
            {"infohash": ih, "name": name[:MAX_NAME], "rate": int(bps)}
            for ih, name, bps in rates
            if int(bps) > 0
        ]
        total = sum(c["rate"] for c in channels)
        if key == "peak_up":
            note_upload_rate(total, now=now)
        peak = getattr(store, key)
        if total > (peak["rate"] if peak else 0):
            channels = _fastest(channels)
            setattr(store, key, {"rate": total, "at": now, "channels": channels})
            store.dirty = True


def open_channel(infohash_hex, name="", now=None):
    """Count a channel as opened; its Session adds up the rest."""
    store = load()
    c = store.touch(infohash_hex, time.time() if now is None else now)
    c["opens"] += 1
    store.opens += 1
    if name:
        c["name"] = name[:MAX_NAME]
    return Session(infohash_hex)


class Session:
    """A channel while it is open."""

    def __init__(self, infohash_hex):
        self.infohash = infohash_hex
        self.synced = dict.fromkeys(SYNCED, 0)  # counted already

    def sync(
        self,
        got,
        sent,
        secs,
        stalls,
        stall_secs,
        repeats,
        remux_repeats,
        repeat_secs,
        *,
        save=False,
        force=True,
        now=None,
    ):
        """Bring the stats up to these totals since the channel opened: only what
        they grew since the last time is added."""
        now = time.time() if now is None else now
        store = load()
        c = store.touch(self.infohash, now)
        totals = (
            got,
            sent,
            secs,
            stalls,
            stall_secs,
            repeats,
            remux_repeats,
            repeat_secs,
        )
        for key, total in zip(SYNCED, totals, strict=True):
            grown = max(0, total - self.synced[key])
            self.synced[key] += grown
            c[key] += grown
            setattr(store, key, getattr(store, key) + grown)
        if save:
            _save(force)


_save = save  # sync()'s own `save` argument hides it


def totals():
    """The stats of all channels together."""
    return load().totals() | {"top_up_rate": top_up_rate()}


def channels():
    """The stats of each channel, copies."""
    return [{"infohash": ih, **c} for ih, c in load().channels.items()]


def channel(infohash_hex):
    """A channel's stats, or None if it was never opened."""
    c = load().channels.get(infohash_hex)
    return None if c is None else dict(c)
