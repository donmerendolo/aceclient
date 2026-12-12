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
        _data = {i["infohash"]: i for i in items}
        _next_fetch = time.monotonic() + TTL
    except Exception as e:  # noqa: BLE001 - the index is only a hint
        # keep whatever we had, and don't make every channel wait on a dead API
        log.warning("cannot fetch Ace's channel index: %r", e)
        collect.index(None, repr(e))
        _next_fetch = time.monotonic() + RETRY_AFTER
    return _data


def describe(index, infohash):
    """One line with what Ace's index says about a channel."""
    if index is None:
        return "Ace's index unavailable"
    e = index.get(infohash.hex())
    if not e:
        return "not in Ace's index of live channels"
    age = (time.time() - e.get("availability_updated_at", 0)) / 60
    parts = [f"availability {e.get('availability', 0):.2f} (updated {age:.0f} min ago)"]
    if e.get("bitrate"):
        parts.append(f"bitrate {e['bitrate'] / 1e3:.0f} KB/s")
    for key in ("categories", "country", "language"):
        if e.get(key):
            parts.append(f"{key} {','.join(e[key])}")
    return "listed in Ace's index: " + ", ".join(parts)
