"""Ace's public channel index (what its search shows).

Every published channel it currently sees alive, with an availability score in
[0.75, 1]; dead ones drop out. Downloaded whole, so Ace doesn't learn which
channel we are about to watch.
"""

import json
import logging
import time

from .config import cfg
from .net import http_get

log = logging.getLogger("ace")

INDEX_URL = "https://api.acestream.me/all?api_version=1&api_key=test_api_key"
_data = None  # {infohash hex: (availability, updated_at, name)}
_next_fetch = 0.0  # monotonic time after which the index is downloaded again


def live_index():
    """Ace's index of live published channels, or None if it can't be fetched."""
    global _data, _next_fetch
    if time.monotonic() < _next_fetch:
        return _data
    try:
        items = json.loads(http_get(INDEX_URL, 15))
        _data = {
            i["infohash"]: (
                i.get("availability", 0),
                i.get("availability_updated_at", 0),
                i.get("name", ""),
            )
            for i in items
        }
        _next_fetch = time.monotonic() + cfg.index.ttl
    except Exception as e:  # noqa: BLE001 - the index is only a hint
        # keep whatever we had, and don't make every channel wait on a dead API
        log.warning("cannot fetch Ace's channel index: %r", e)
        _next_fetch = time.monotonic() + cfg.index.retry_after
    return _data
