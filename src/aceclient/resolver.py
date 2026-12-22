"""Resolving the content ids in the lists: into infohashes (to tell which channels
are live) and into transport files (kept, for contrib/sources.py and for opening
the channel at once).

One resolver for all lists: the same id in several lists, or lists filtered at the
same time, cost one request, never more than `playlists.workers` at once; and when
the servers fail or ask us to wait, everything pauses together."""

import asyncio
import concurrent.futures
import json
import logging
import os
import threading
import time

from .config import ago, backoff, cfg, state_path
from .transport import (
    Transport,
    UnknownContentId,
    have_transport,
    transport_for,
)
from .writer import keep

log = logging.getLogger("ace")

WORKERS = 4  # content ids resolved in parallel the first time
# an id no server knew (or that isn't a live stream): asked about again after
# this long, twice as long after each such answer, up to UNKNOWN_MAX_WAIT. Kept
# across restarts, next to the resolved ids
UNKNOWN_RETRY = 6 * 3600.0
UNKNOWN_MAX_WAIT = 7 * 86400.0
# the servers failing (no answer, errors): nothing is asked of them for
# OUTAGE_BACKOFF, twice as long after each failure in a row, up to
# OUTAGE_MAX_WAIT; a Retry-After is waited for, up to that too
OUTAGE_BACKOFF = 60.0
OUTAGE_MAX_WAIT = 900.0
TRANSPORT_EVERY = 2.0  # seconds between fetching the transport files of the lists
MAX_UNKNOWN = 10_000  # cap on unknown content ids remembered across restarts


def cache_file():
    if cfg.playlists.cache_file:
        return cfg.playlists.cache_file
    return state_path("infohashes.json")


class Resolver:
    def __init__(self):
        self.infohashes = {}  # content id -> (infohash hex or None if unknown; when)
        self.loaded_from = None  # cache file already read into infohashes
        self.saved = 0  # resolved ids in the cache file
        self.pool = None  # the resolving threads, made when first needed
        self.inflight = {}  # content id -> Future of its resolution
        self.lock = threading.RLock()  # RLock: a finished future's callback runs now
        self.down_until = 0.0  # servers failing, or asking to wait: until then
        # the content ids in each configured list, as last read: list name ->
        # {content id: its name there}. Written from the threads that read the
        # lists, read from the event loop: only under the lock, and each list
        # replaced whole, so ids taken out of a list are gone from here too
        self.lists = {}
        self.list_infohashes = {}  # list name -> set of infohash hexes in it
        self.in_lists = {}  # the same the other way: infohash -> names of its lists
        # content ids no server knew, or that aren't a live stream: id -> [times
        # in a row, Unix time to ask again]. Kept in a file next to the cache, so
        # a restart doesn't ask about all of them again
        self.unknown = {}
        self.unknown_from = None  # file already read into unknown
        self.failures = 0  # times in a row the servers failed (not "unknown")
        self.said = None  # keep_transports: ids it last said were left

    def load_cache(self):
        """Resolved ids from the cache file (once per file); the file is a hint."""
        self.load_unknown()
        path = cache_file()
        with self.lock:
            if not path or path == self.loaded_from:
                return
            self.loaded_from = path
        try:
            with open(path, encoding="utf-8") as f:
                saved = json.load(f)
            if not isinstance(saved, dict):
                raise TypeError("expected a JSON object")
        except FileNotFoundError:
            return
        except (OSError, ValueError, TypeError) as e:
            log.warning("ignoring the id cache %s: %r", path, e)
            return
        used = 0
        with self.lock:
            for cid, infohash in saved.items():
                # an id whose transport file is kept is worked out from that file
                # again, not taken from here: a fix to how infohashes are computed
                # then reaches every id at once, with nothing to clear by hand
                if not have_transport(cid):
                    self.infohashes.setdefault(cid, (infohash, time.monotonic()))
                    used += 1
            self.saved = used  # so the next save writes what the files gave
        log.info("loaded %d resolved ids from %s", used, path)

    def save_cache(self):
        """Write the resolved ids (unknown ones are retried after a restart anyway)."""
        path = cache_file()
        with self.lock:
            resolved = {cid: ih for cid, (ih, _) in self.infohashes.items() if ih}
            if not path or len(resolved) == self.saved:
                return
            data = json.dumps(resolved).encode()
            self.saved = len(resolved)
            # enqueue inside the lock so an older snapshot can't overwrite a newer one
            keep(path, data, "the resolved ids")

    def unknown_file(self):
        path = cache_file()
        return os.path.join(os.path.dirname(path), "unknown.json") if path else None

    def load_unknown(self):
        """The ids known to be unknown, from their file (once per file)."""
        path = self.unknown_file()
        with self.lock:
            if not path or path == self.unknown_from:
                return
            self.unknown_from = path
        try:
            with open(path, encoding="utf-8") as f:
                saved = json.load(f)
            if not isinstance(saved, dict):
                raise TypeError("expected a JSON object")
            loaded = {cid: [int(n), float(until)] for cid, (n, until) in saved.items()}
        except FileNotFoundError:
            return
        except (OSError, ValueError, TypeError) as e:
            log.warning("ignoring %s: %r", path, e)
            return
        with self.lock:
            for cid, entry in loaded.items():
                self.unknown.setdefault(cid, entry)
        log.info("loaded %d content ids no server knew from %s", len(loaded), path)

    def mark_unknown(self, cid):
        """No server knew it (or it isn't a live stream): don't ask again for
        unknown_retry seconds, twice as long each time it happens in a row.
        Returns how long that is. Counted once per time it is asked: a second
        answer while it is already marked (the lists and the transport files
        asking at once) doesn't double the wait."""
        self.load_unknown()  # else the first one written replaces the file's
        with self.lock:
            n, until = self.unknown.get(cid, [0, 0.0])
            if time.time() < until:
                return until - time.time()
            n += 1
            wait = backoff(n, UNKNOWN_RETRY, UNKNOWN_MAX_WAIT)
            now = time.time()
            self.unknown[cid] = [n, now + wait]
            if len(self.unknown) > MAX_UNKNOWN:
                for old in [k for k, (_, u) in self.unknown.items() if now >= u]:
                    del self.unknown[old]
                while len(self.unknown) > MAX_UNKNOWN:
                    del self.unknown[next(iter(self.unknown))]
            data = json.dumps(self.unknown).encode()
            if path := self.unknown_file():
                keep(path, data, "the unknown ids")
        return wait

    def is_unknown(self, cid):
        """Known to be unknown, and not yet time to ask again."""
        self.load_unknown()  # read once: with the lists unfiltered, nothing else does
        with self.lock:
            entry = self.unknown.get(cid)
        return entry is not None and time.time() < entry[1]

    def cached(self, cid):
        """(True, infohash or None) if the cache answers for this id, else
        (False, None)."""
        with self.lock:
            known = self.infohashes.get(cid)
        if known and known[0]:
            return True, known[0]
        if self.is_unknown(cid):
            return True, None
        return False, None

    def pause(self, secs):
        """Ask the servers nothing for secs (or longer, if already paused longer)."""
        with self.lock:
            self.down_until = max(self.down_until, time.monotonic() + secs)

    def outage(self, e):
        """The servers failed (no answer, errors): pause asking them, the lists and
        the transport files alike. outage_backoff the first time, twice as long
        each time in a row, up to outage_max_wait; what a server asks for
        (Retry-After) if it does, up to that as well. Requests that were out
        together and fail together count once. Returns the pause."""
        with self.lock:
            now = time.monotonic()
            if now < self.down_until:  # another one's failure paused it already
                return self.down_until - now
            self.failures += 1
            asked = getattr(e, "retry_after", None)
            # what a server asks for, but never longer than the longest wait of
            # our own: "Retry-After: inf" (plain HTTP: anyone on the path could
            # send it) would stop resolving until restarted
            pause = min(
                asked
                if asked is not None
                else backoff(self.failures, OUTAGE_BACKOFF, OUTAGE_MAX_WAIT),
                OUTAGE_MAX_WAIT,
            )
            self.pause(pause)
            return pause

    def answered(self):
        """The servers gave an answer (even "unknown"): the next failure starts
        the backoff over."""
        with self.lock:
            self.failures = 0

    def infohash_of(self, cid):
        hit, infohash = self.cached(cid)
        if hit:
            return infohash
        if time.monotonic() < self.down_until and not have_transport(cid):
            return None  # an outage: every id would just wait out the timeouts
        try:
            infohash = Transport(transport_for(cid)).infohash.hex()
        except (UnknownContentId, ValueError):  # unknown id, or not a live stream
            self.answered()
            self.mark_unknown(cid)
            return None
        except Exception as e:  # noqa: BLE001 - servers unreachable: ask again later
            pause = self.outage(e)
            log.info("content id %s: %r; resolving paused for %s", cid, e, ago(pause))
            return None
        self.answered()
        with self.lock:
            self.infohashes[cid] = (infohash, time.monotonic())
        return infohash

    def forget(self, cid):
        with self.lock:
            self.inflight.pop(cid, None)

    def resolve_all(self, cids):
        """{content id: infohash or None}, sharing work with lists filtered
        meanwhile."""
        out, waiting = {}, {}
        with self.lock:
            if self.pool is None:
                self.pool = concurrent.futures.ThreadPoolExecutor(WORKERS, "resolve")
            for cid in cids:
                hit, out[cid] = self.cached(cid)
                if hit:
                    continue
                fut = self.inflight.get(cid)
                if fut is None:
                    fut = self.inflight[cid] = self.pool.submit(self.infohash_of, cid)
                    fut.add_done_callback(lambda _, c=cid: self.forget(c))
                waiting[cid] = fut
        for cid, fut in waiting.items():
            out[cid] = fut.result()
        return out

    def set_list(self, name, ids, infohashes=None):
        """The content ids now in a list ({id: its name there}), and any bare
        infohashes it carries."""
        with self.lock:
            self.lists[name] = ids
            self._set_infohashes(name, infohashes)

    def set_list_infohashes(self, name, infohashes):
        """Record the resolved infohashes of a tracked list, for deduplication."""
        with self.lock:
            if name in self.lists:
                self._set_infohashes(name, infohashes)

    def _set_infohashes(self, name, infohashes):
        """A list's infohashes (None: none known), in both directions. Under the
        lock; costs the size of the list, whatever the number of lists."""
        for ih in self.list_infohashes.pop(name, ()):
            names = self.in_lists[ih]
            names.discard(name)
            if not names:
                del self.in_lists[ih]
        if infohashes is not None:
            self.list_infohashes[name] = set(infohashes)
            for ih in self.list_infohashes[name]:
                self.in_lists.setdefault(ih, set()).add(name)

    def in_earlier_list(self, infohash, name):
        """Whether a list alphabetically before `name` has this infohash, as
        that list was last read."""
        with self.lock:
            return any(other < name for other in self.in_lists.get(infohash, ()))

    def all_list_infohashes(self):
        """Infohashes present in any configured list (used so the built-in
        index list deduplicates last)."""
        with self.lock:
            return set(self.in_lists)

    def transport_for_infohash(self, infohash_hex):
        """Any kept transport file bytes whose infohash matches (local only)."""
        with self.lock:
            cids = sorted(
                cid for cid, (ih, _) in self.infohashes.items() if ih == infohash_hex
            )
        for cid in cids:
            if not have_transport(cid):
                continue
            try:
                raw = transport_for(cid)
                if Transport(raw).infohash.hex() == infohash_hex:
                    return raw
            except (ValueError, OSError):
                continue
        return None

    def trackers_for(self, infohash_hex):
        """Union of tracker URLs from all kept transport files sharing this
        infohash (local disk/memory only: never makes network requests)."""
        with self.lock:
            cids = {
                cid for cid, (ih, _) in self.infohashes.items() if ih == infohash_hex
            }
            unmapped = [
                cid
                for ids in self.lists.values()
                for cid in ids
                if cid not in self.infohashes
            ]
        for cid in unmapped:
            if not have_transport(cid):
                continue
            try:
                ih = Transport(transport_for(cid)).infohash.hex()
            except (ValueError, OSError):
                continue
            with self.lock:
                self.infohashes.setdefault(cid, (ih, time.monotonic()))
            if ih == infohash_hex:
                cids.add(cid)
        urls = {}
        for cid in sorted(cids):
            if not have_transport(cid):
                continue
            try:
                t = Transport(transport_for(cid))
            except (ValueError, OSError):
                continue
            for u in t.trackers:
                urls.setdefault(u, None)
        return list(urls)

    def keep_lists(self, names):
        """Forget the lists no longer configured."""
        with self.lock:
            for name in [n for n in self.lists if n not in names]:
                self.drop_list(name)

    def drop_list(self, name):
        """Forget a list: its ids no longer count as listed, nor deduplicate others."""
        with self.lock:
            self.lists.pop(name, None)
            self._set_infohashes(name, None)

    def listed(self):
        """Every content id in the lists (a copy: safe to go through)."""
        with self.lock:
            return {cid for ids in self.lists.values() for cid in ids}

    def missing_transports(self):
        """Listed ids whose transport file we don't have and that are worth asking
        for."""
        return sorted(
            cid
            for cid in self.listed()
            if not have_transport(cid) and not self.is_unknown(cid)
        )

    def where(self, cid):
        """Which list an id comes from, and its name there, for the log."""
        with self.lock:
            found = [(n, ids[cid]) for n, ids in self.lists.items() if cid in ids]
        if not found:
            return "?"
        (first, name), more = found[0], len(found) - 1
        return f"{first}: {name}" + (f", and {more} more lists" if more else "")

    async def keep_transports(self):
        """Fetch the transport file of every id in the lists, not only of the
        channels opened, one at a time, `transport_every` seconds apart. When the
        servers fail, everything pauses (see outage): this and the lists' own
        resolving, which ask the same servers."""
        while True:
            await asyncio.sleep(TRANSPORT_EVERY)
            if not cfg.playlists.keep_transports:
                continue
            if (wait := self.down_until - time.monotonic()) > 0:
                await asyncio.sleep(wait)
                continue
            try:
                await self.fetch_next_transport()
            except Exception:  # a bug here must not stop it for good, unseen
                log.exception("fetching transport files")

    async def fetch_next_transport(self):
        """One step of keep_transports: the next missing transport file."""
        # missing_transports() checks have_transport() on disk: run off the event loop
        todo = await asyncio.to_thread(self.missing_transports)
        if todo and (self.said is None or len(todo) > self.said):  # new ids
            log.info("transport files: %d listed ids to fetch", len(todo))
        self.said = len(todo)
        # not one the lists are resolving right now: that asks the same servers
        with self.lock:
            cid = next((c for c in todo if c not in self.inflight), None)
        if cid is None:
            return
        try:
            raw = await asyncio.to_thread(transport_for, cid)
            got = f"published as {Transport(raw).name.strip()!r}"
            self.answered()
        except UnknownContentId:
            self.answered()
            got = f"no server knows it; asked again in {ago(self.mark_unknown(cid))}"
        except ValueError as e:  # resolved, but not a live stream
            self.answered()
            wait = self.mark_unknown(cid)
            got = f"not a live stream ({e}); asked again in {ago(wait)}"
        except Exception as e:  # noqa: BLE001 - servers failing: back off
            log.info(
                "transport file of %s (%s): %r; resolving paused for %s",
                cid[:8],
                self.where(cid),
                e,
                ago(self.outage(e)),
            )
            return
        self.said -= 1
        log.info(
            "transport file of %s (%s): %s; %d left",
            cid[:8],
            self.where(cid),
            got,
            self.said,
        )


resolver = Resolver()
