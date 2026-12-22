"""Ace's public channel index (what its search shows).

Every published channel it currently sees alive, with an availability score in
[0.75, 1]; dead ones drop out. Downloaded whole, so Ace doesn't learn which
channel we are about to watch.
"""

import json
import logging
import threading
import time

from . import collect
from .net import http_get

log = logging.getLogger("ace")

TTL = 300.0  # how long a downloaded copy is used
RETRY_AFTER = 60.0  # after a failed download of the index, wait this long

INDEX_URL = "https://api.acestream.me/all?api_version=1&api_key=test_api_key"
_data = None  # {infohash hex: entry dict as the API returns it}
# {infohash hex: name}, of all listed since we started: a channel drops out of the
# index for a while (an hour or two, measured) and it's then that it can't be opened
_names = {}
MAX_NAMES = 10_000
_next_fetch = 0.0  # monotonic time after which the index is downloaded again
_lock = threading.Lock()


def live_index():
    """Ace's index of live published channels, or None if it can't be fetched.

    One copy for everything (channels, every playlist), downloaded at most once per
    TTL (5 min); playlists filtered at the same time wait for the same download."""
    with _lock:
        return _fetch() if time.monotonic() >= _next_fetch else _data


def _fetch():
    global _data, _next_fetch
    try:
        raw = http_get(INDEX_URL, 15)
        collect.index(raw)
        items = json.loads(raw)
        if not isinstance(items, list):
            raise TypeError("expected a JSON list")
        _data = {
            i["infohash"]: i
            for i in items
            if isinstance(i, dict) and isinstance(i.get("infohash"), str)
        }
        for ih, i in _data.items():
            if isinstance(name := i.get("name"), str) and name.strip():
                _names.pop(ih, None)  # the last listed goes last
                _names[ih] = name.strip()
        while len(_names) > MAX_NAMES:
            del _names[next(iter(_names))]
        _next_fetch = time.monotonic() + TTL
    except Exception as e:  # noqa: BLE001 - the index is only a hint
        # keep whatever we had, and don't make every channel wait on a dead API
        log.warning("cannot fetch Ace's channel index: %r", e)
        collect.index(None, repr(e))
        _next_fetch = time.monotonic() + RETRY_AFTER
    return _data


def name_of(ih):
    """The name Ace's index gives an infohash (hex), or gave it when it last
    listed it; None if it never did."""
    return _names.get(ih)


def describe(index, infohash):
    """One line with what Ace's index says about a channel."""
    if index is None:
        return "Ace's index unavailable"
    e = index.get(infohash.hex())
    if not isinstance(e, dict):
        return "not in Ace's index of live channels"
    updated = e.get("availability_updated_at")
    updated = updated if isinstance(updated, int | float) else 0
    avail = e.get("availability")
    avail = avail if isinstance(avail, int | float) else 0
    age = (time.time() - updated) / 60
    parts = [f"availability {avail:.2f} (updated {age:.0f} min ago)"]
    bitrate = e.get("bitrate")
    if isinstance(bitrate, int | float) and bitrate:
        parts.append(f"bitrate {bitrate / 1e3:.0f} KB/s")
    for key in ("categories", "country", "language"):
        vals = e.get(key)
        if isinstance(vals, list) and vals:
            parts.append(f"{key} {','.join(str(v) for v in vals)}")
    return "listed in Ace's index: " + ", ".join(parts)
