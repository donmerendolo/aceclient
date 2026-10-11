"""Live-only playlists: an M3U of Ace channels minus the ones that are down.

Each entry's content id is resolved once into its infohash (the same request as
opening the channel; the answer never changes, so it is kept) and looked up in
Ace's index of live channels. Entries without an Ace id are kept as they are.
"""

import asyncio
import concurrent.futures
import logging
import re
import time

from .config import cfg
from .index import live_index
from .net import http_get
from .transport import Transport, resolve_content_id

log = logging.getLogger("ace")

CONTENT_ID = re.compile(r"(?:acestream://|[?&](?:id|content_id)=)([0-9a-fA-F]{40})")
INFOHASH = re.compile(r"[?&]infohash=([0-9a-fA-F]{40})")
_infohashes = {}  # content id -> (infohash hex, or None if no server knew it; when)


def infohash_of(cid):
    known = _infohashes.get(cid)
    if known and (
        known[0] or time.monotonic() - known[1] < cfg.playlists.unknown_retry
    ):
        return known[0]
    try:
        infohash = Transport(resolve_content_id(cid)).infohash.hex()
    except Exception:  # noqa: BLE001 - an id that doesn't resolve is just not live
        infohash = None
    _infohashes[cid] = (infohash, time.monotonic())
    return infohash


def entries(text):
    """(header lines, [(entry lines, URL)]) of an M3U; directives stay with their URL."""
    lines = text.splitlines()
    header = lines[:1] if lines and lines[0].startswith("#EXTM3U") else []
    blocks, pending = [], []
    for line in lines[len(header) :]:
        if not line.strip() or line.startswith("#"):
            pending.append(line)
        else:
            blocks.append((pending, line.strip()))
            pending = []
    return header, blocks, pending


def live_only(text, name):
    index = live_index()
    if index is None:  # can't tell: better the whole list than an empty one
        log.warning("playlist %s: Ace's index unavailable, serving it unfiltered", name)
        return text
    header, blocks, trailer = entries(text)
    cids = {m.group(1).lower() for _, url in blocks if (m := CONTENT_ID.search(url))}
    with concurrent.futures.ThreadPoolExecutor(cfg.playlists.workers) as pool:
        resolved = dict(zip(cids, pool.map(infohash_of, cids), strict=True))
    out, live, ace, unknown = list(header), 0, 0, 0
    for lines, url in blocks:
        if m := INFOHASH.search(url):
            infohash = m.group(1).lower()
        elif m := CONTENT_ID.search(url):
            infohash = resolved[m.group(1).lower()]
            unknown += infohash is None
        else:
            out += [*lines, url]  # not an Ace channel: keep it
            continue
        ace += 1
        if infohash in index:
            live += 1
            out += [*lines, url]
    log.info(
        "playlist %s: %d of %d Ace channels live (%d ids don't resolve to a live stream)",
        name,
        live,
        ace,
        unknown,
    )
    return "\n".join([*out, *trailer]) + "\n"


async def keep_warm(every=600.0):
    """Filter every configured playlist now and then, so the content ids in them
    are already resolved when Dispatcharr asks (the first pass can take a while)."""
    while True:
        for name in list(cfg.playlists.sources):
            try:
                await asyncio.to_thread(playlist, name)
            except Exception as e:  # noqa: BLE001 - retried on the next pass
                log.warning("playlist %s: %r", name, e)
        await asyncio.sleep(every)


def playlist(name):
    """The live-only version of a configured playlist, or None if there's no such name."""
    source = cfg.playlists.sources.get(name)
    if source is None:
        return None
    if source.startswith(("http://", "https://")):
        text = http_get(source, 30).decode("utf-8", errors="replace")
    else:
        with open(source, encoding="utf-8", errors="replace") as f:
            text = f.read()
    return live_only(text, name)
