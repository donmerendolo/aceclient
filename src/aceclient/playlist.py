"""Live-only playlists: an M3U of Ace channels minus the ones that are down.

Each entry's content id is resolved once into its infohash (the same request as
opening the channel; the answer never changes, so it is kept) and looked up in
Ace's index of live channels. Entries without an Ace id are kept as they are.
"""

import asyncio
import concurrent.futures
import contextlib
import json
import logging
import os
import re
import threading
import time

from .config import cfg
from .index import live_index
from .net import http_get
from .transport import (
    ResolveFailed,
    Transport,
    UnknownContentId,
    have_transport,
    transport_for,
)

log = logging.getLogger("ace")

CONTENT_ID = re.compile(r"(?:acestream://|[?&](?:id|content_id)=)([0-9a-fA-F]{40})")
INFOHASH = re.compile(r"[?&]infohash=([0-9a-fA-F]{40})")
_infohashes = {}  # content id -> (infohash hex, or None if no server knew it; when)
_loaded_from = None  # cache file already read into _infohashes
_saved = 0  # resolved ids in the cache file
# one pool and one resolution per id for all lists: the same id in several lists, or
# lists filtered at the same time, cost one request, and never more than `workers`
_pool, _pool_size = None, 0
_inflight = {}  # content id -> Future of its resolution
_lock = threading.RLock()  # RLock: a finished future's callback runs right away
_resolver_down_until = 0.0
_listed = set()  # content ids in the configured lists, as last read
_unknown_at = {}  # content id -> when no server knew it, for keep_transports


def cache_file():
    if cfg.playlists.cache_file:
        return cfg.playlists.cache_file
    state = os.environ.get("STATE_DIRECTORY", "").split(":")[0]
    return os.path.join(state, "infohashes.json") if state else None


def load_cache():
    """Resolved ids from the cache file (once per file); the file is just a hint."""
    global _loaded_from, _saved
    path = cache_file()
    if not path or path == _loaded_from:
        return
    _loaded_from = path
    try:
        with open(path, encoding="utf-8") as f:
            saved = json.load(f)
    except FileNotFoundError:
        return
    except (OSError, ValueError) as e:
        log.warning("ignoring the id cache %s: %r", path, e)
        return
    for cid, infohash in saved.items():
        _infohashes.setdefault(cid, (infohash, time.monotonic()))
    _saved = len(saved)
    log.info("loaded %d resolved ids from %s", len(saved), path)


def save_cache():
    """Write the resolved ids (unknown ones are retried after a restart anyway)."""
    global _saved
    path = cache_file()
    resolved = {cid: ih for cid, (ih, _) in _infohashes.items() if ih}
    if not path or len(resolved) == _saved:
        return
    tmp = f"{path}.{threading.get_ident()}.tmp"  # lists may be filtered concurrently
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(resolved, f)
        os.replace(tmp, path)  # never leave a half-written cache behind
        _saved = len(resolved)
    except OSError as e:
        log.warning("can't write the id cache %s: %r", path, e)
        with contextlib.suppress(OSError):
            os.remove(tmp)


def cached(cid):
    """(True, infohash or None) if the cache answers for this id, else (False, None)."""
    known = _infohashes.get(cid)
    if known and (
        known[0] or time.monotonic() - known[1] < cfg.playlists.unknown_retry
    ):
        return True, known[0]
    return False, None


def infohash_of(cid):
    hit, infohash = cached(cid)
    if hit:
        return infohash
    global _resolver_down_until
    if time.monotonic() < _resolver_down_until:
        return None  # an outage: every id would just wait out the timeouts
    try:
        infohash = Transport(transport_for(cid)).infohash.hex()
    except (UnknownContentId, ValueError):  # unknown id, or not a live stream
        infohash = None
    except Exception as e:  # noqa: BLE001 - servers unreachable: ask again later
        # a server asking for a longer pause gets it
        pause = max(cfg.playlists.outage_backoff, getattr(e, "retry_after", 0) or 0)
        log.info(
            "content id %s: %r; resolving paused for %.0fs",
            cid,
            e,
            pause,
        )
        _resolver_down_until = time.monotonic() + pause
        return None
    _infohashes[cid] = (infohash, time.monotonic())
    return infohash


def forget(cid):
    with _lock:
        _inflight.pop(cid, None)


def resolve_all(cids):
    """{content id: infohash or None}, sharing work with lists filtered meanwhile."""
    global _pool, _pool_size
    out, waiting = {}, {}
    with _lock:
        if _pool_size != cfg.playlists.workers:
            if _pool:
                _pool.shutdown(wait=False)
            _pool = concurrent.futures.ThreadPoolExecutor(
                cfg.playlists.workers, "resolve"
            )
            _pool_size = cfg.playlists.workers
        for cid in cids:
            hit, out[cid] = cached(cid)
            if hit:
                continue
            fut = _inflight.get(cid)
            if fut is None:
                fut = _inflight[cid] = _pool.submit(infohash_of, cid)
                fut.add_done_callback(lambda _, c=cid: forget(c))
            waiting[cid] = fut
    for cid, fut in waiting.items():
        out[cid] = fut.result()
    return out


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
    load_cache()
    resolved = resolve_all(cids)
    save_cache()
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


async def keep_warm():
    """Filter every configured playlist now and then, so the content ids in them
    are already resolved when Dispatcharr asks (the first pass can take a while)."""
    while True:
        for name in list(cfg.playlists.sources):
            try:
                await asyncio.to_thread(playlist, name)
            except Exception as e:  # noqa: BLE001 - retried on the next pass
                log.warning("playlist %s: %r", name, e)
        await asyncio.sleep(cfg.playlists.refresh_every)


def missing_transports():
    """Listed ids whose transport file we don't have and that are worth asking for."""
    now = time.monotonic()
    return sorted(
        cid
        for cid in _listed
        if not have_transport(cid)
        and now - _unknown_at.get(cid, -1e18) >= cfg.playlists.unknown_retry
    )


async def keep_transports():
    """Fetch the transport file of every id in the lists, not only of the channels
    opened, one at a time: `transport_every` seconds apart, twice as long after each
    failure (up to `transport_max_wait`), or what a server asks for with
    Retry-After. A pause it sets also holds the lists' own resolving, and the other
    way round: both ask the same servers."""
    global _resolver_down_until
    failures, said = 0, None
    while True:
        await asyncio.sleep(cfg.playlists.transport_every)
        if not cfg.playlists.keep_transports:
            continue
        if (wait := _resolver_down_until - time.monotonic()) > 0:
            await asyncio.sleep(wait)
            continue
        todo = missing_transports()
        if len(todo) != said and todo:
            log.info("transport files: %d listed ids still to fetch", len(todo))
        said = len(todo)
        if not todo:
            continue
        cid = todo[0]
        try:
            await asyncio.to_thread(transport_for, cid)
        except UnknownContentId:
            _unknown_at[cid] = time.monotonic()
        except ValueError:  # resolved, but not a live stream: nothing to keep
            _unknown_at[cid] = time.monotonic()
        except Exception as e:  # noqa: BLE001 - servers failing: back off
            failures += 1
            asked = (
                getattr(e, "retry_after", None)
                if isinstance(e, ResolveFailed)
                else None
            )
            pause = (
                asked
                if asked is not None
                else min(
                    cfg.playlists.transport_max_wait,
                    cfg.playlists.transport_every * 2**failures,
                )
            )
            log.info("transport file of %s: %r; next try in %.0fs", cid, e, pause)
            _resolver_down_until = max(_resolver_down_until, time.monotonic() + pause)
            continue
        failures = 0


def playlist(name):
    """The live-only version of a configured playlist (unchanged with filter = false),
    or None if there's no such name."""
    source = cfg.playlists.sources.get(name)
    if source is None:
        return None
    if source.startswith(("http://", "https://")):
        text = http_get(source, 30, lan_direct=True).decode("utf-8", errors="replace")
    else:
        with open(source, encoding="utf-8", errors="replace") as f:
            text = f.read()
    _listed.update(m.group(1).lower() for m in CONTENT_ID.finditer(text))
    return live_only(text, name) if cfg.playlists.filter else text
