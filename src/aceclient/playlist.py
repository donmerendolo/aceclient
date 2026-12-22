"""Live-only playlists: an M3U of Ace channels minus the ones that are down.

Each entry's content id is resolved once into its infohash (the same request as
opening the channel; the answer never changes, so it is kept: see resolver.py)
and looked up in Ace's index of live channels. Entries without an Ace id are kept
as they are.
"""

import asyncio
import logging
import math
import re
import threading
import urllib.error

from . import collect
from .config import cfg
from .index import live_index
from .net import MAX_BODY, http_get
from .resolver import resolver
from .transport import CID_RE

log = logging.getLogger("ace")

# a list name the pattern may take: it goes into a URL, so nothing that could
# change more than its own place in it (no "/", ".", "%", "?", "#", ":", "@")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
MAX_PATTERNED = 64  # patterned playlist names kept warm at most
patterned = set()  # names served through the pattern: kept warm like the others
_patterned_lock = threading.Lock()

CONTENT_ID = re.compile(rf"(?:acestream://|[?&](?:id|content_id)=)({CID_RE.pattern})")
INFOHASH = re.compile(rf"[?&]infohash=({CID_RE.pattern})")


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


def title(lines):
    """A channel's name in its #EXTINF line: after the first comma outside the
    quoted attributes (tvg-name="A, B" has commas of its own)."""
    for line in lines:
        if line.startswith("#EXTINF"):
            quoted = False
            for i, ch in enumerate(line):
                if ch == '"':
                    quoted = not quoted
                elif ch == "," and not quoted:
                    return line[i + 1 :].strip()
    return "?"


def filter_list(text, name, *, live=True, deduplicate=False):
    index = None
    if live:
        index = live_index()
        if index is None:  # can't tell: better the whole list than an empty one
            log.warning(
                "playlist %s: Ace's index unavailable, serving it unfiltered", name
            )
            live = False
            if not deduplicate:
                return text
    header, blocks, trailer = entries(text)
    cids = {m.group(1).lower() for _, url in blocks if (m := CONTENT_ID.search(url))}
    resolver.load_cache()
    resolved = resolver.resolve_all(cids)
    resolver.save_cache()
    seen = set()  # infohashes kept from this list so far
    list_ihs = set()
    out, kept, ace, unknown, dupes = list(header), 0, 0, 0, 0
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
        if live and (infohash is None or infohash not in index):
            continue
        if infohash is not None:
            list_ihs.add(infohash)
        if deduplicate and infohash is not None:
            if infohash in seen or resolver.in_earlier_list(infohash, name):
                dupes += 1
                continue
            seen.add(infohash)
        kept += 1
        out += [*lines, url]
    resolver.set_list_infohashes(name, list_ihs)
    if live and deduplicate:
        log.info(
            "playlist %s: %d of %d Ace channels live (%d duplicate infohashes, "
            "%d ids don't resolve to a live stream)",
            name,
            kept,
            ace,
            dupes,
            unknown,
        )
    elif live:
        log.info(
            "playlist %s: %d of %d Ace channels live (%d ids don't resolve to a live stream)",
            name,
            kept,
            ace,
            unknown,
        )
    else:
        log.info(
            "playlist %s: %d of %d Ace channels kept (%d duplicate infohashes, "
            "%d unresolved)",
            name,
            kept,
            ace,
            dupes,
            unknown,
        )
    return "\n".join([*out, *trailer]) + "\n"


def live_only(text, name):
    return filter_list(text, name, live=True, deduplicate=False)


loaded = False  # every configured list read once since starting (keep_warm)


async def keep_warm():
    """Filter every configured playlist now and then, so the content ids in them
    are already resolved when Dispatcharr asks (the first pass can take a while)."""
    global loaded
    while True:
        names = set(cfg.playlists.sources)
        if cfg.playlists.pattern:  # those asked for through it, while it is set
            with _patterned_lock:
                names |= patterned
        names = sorted(names)
        resolver.keep_lists(names)
        for name in names:
            try:
                await asyncio.to_thread(playlist, name)
            except Exception as e:  # noqa: BLE001 - retried on the next pass
                log.warning("playlist %s: %r", name, e)
        loaded = True
        await asyncio.sleep(max(1.0, cfg.playlists.refresh_every))


def source_of(name):
    """Where a list comes from: its own entry in sources, else the pattern with a
    valid name in it; None: no such list."""
    if name in cfg.playlists.sources:
        return cfg.playlists.sources[name]
    if cfg.playlists.pattern and NAME.fullmatch(name):
        return cfg.playlists.pattern.replace("{name}", name)
    return None


def read_source(source):
    """The text of a list: an http(s) URL or a local file."""
    if source.startswith(("http://", "https://")):
        return http_get(source, 30, lan_direct=True).decode("utf-8", errors="replace")
    with open(source, encoding="utf-8", errors="replace") as f:
        text = f.read(MAX_BODY + 1)
    if len(text) > MAX_BODY:
        raise ValueError(f"playlist over {MAX_BODY} bytes: {source!r}")
    return text


def playlist(name):
    """The live-only version of a configured playlist (unchanged with filter = false),
    or None if there's no such name."""
    source = source_of(name)
    if source is None:
        return None
    try:
        text = read_source(source)
    except urllib.error.HTTPError as e:
        if e.code == 404 and name not in cfg.playlists.sources:
            # a name the pattern made that the source no longer has (renamed):
            # kept, it would go on deduplicating the lists after it, for ever
            with _patterned_lock:
                patterned.discard(name)
            resolver.drop_list(name)
        raise
    collect.playlist(name, text)
    if name not in cfg.playlists.sources:  # through the pattern, and it exists
        with _patterned_lock:
            if len(patterned) < MAX_PATTERNED:
                patterned.add(name)
    ids, bare_ihs = {}, set()
    for lines, url in entries(text)[1]:
        if m := CONTENT_ID.search(url):
            ids.setdefault(m.group(1).lower(), title(lines))
        elif m := INFOHASH.search(url):
            bare_ihs.add(m.group(1).lower())
    resolver.set_list(name, ids, bare_ihs)
    if cfg.playlists.filter or cfg.playlists.deduplicate:
        return filter_list(
            text,
            name,
            live=cfg.playlists.filter,
            deduplicate=cfg.playlists.deduplicate,
        )
    return text


def _csv_set(query, key):
    vals = set()
    for raw in query.get(key, ()):
        for part in raw.split(","):
            if s := part.strip().lower():
                vals.add(s)
    return vals


def _float_param(query, key):
    raw = (query.get(key) or [""])[0].strip()
    if not raw:
        return None
    try:
        val = float(raw)
    except ValueError as e:
        raise ValueError(f"invalid {key}: {raw!r}") from e
    if not math.isfinite(val) or val < 0:
        raise ValueError(f"invalid {key}: {raw!r}")
    return val


def index_playlist(base_url, query=None, *, deduplicate=False):
    """Build an M3U playlist from Ace's public live index, or None if unavailable.

    Optional query filters (AND across parameters, OR across comma-separated
    values): country, lang, category, min_availability, min_bitrate (declared
    KB/s; note that many live channels omit bitrate and declared bitrates may
    not match the real stream), and name (case-insensitive substring).
    When deduplicate is True, infohashes already in any configured list are
    dropped so this list always deduplicates last.
    """
    q = query or {}
    countries = _csv_set(q, "country")
    langs = _csv_set(q, "lang")
    cats = _csv_set(q, "category")
    min_avail = _float_param(q, "min_availability")
    min_br = _float_param(q, "min_bitrate")
    name_sub = (q.get("name") or [""])[0].strip().lower()

    idx = live_index()
    if idx is None:
        return None
    skip = resolver.all_list_infohashes() if deduplicate else set()
    base = base_url.rstrip("/")

    items = []
    for ih, e in idx.items():
        if not isinstance(e, dict):
            continue
        ih_low = ih.lower()
        if ih_low in skip:
            continue
        if countries and not (
            countries & {str(c).lower() for c in (e.get("country") or ())}
        ):
            continue
        if langs and not (langs & {str(x).lower() for x in (e.get("language") or ())}):
            continue
        if cats and not (cats & {str(c).lower() for c in (e.get("categories") or ())}):
            continue
        avail = e.get("availability")
        avail_v = float(avail) if isinstance(avail, int | float) else 0.0
        if min_avail is not None and avail_v < min_avail:
            continue
        br = e.get("bitrate")
        br_kb = float(br) / 1000.0 if isinstance(br, int | float) else 0.0
        if min_br is not None and br_kb < min_br:
            continue
        raw_name = str(e.get("name") or ih_low).replace("\r", " ").replace("\n", " ")
        clean_name = raw_name.strip() or ih_low
        if name_sub and name_sub not in clean_name.lower():
            continue
        cat_list = e.get("categories")
        group = (
            str(cat_list[0]).replace('"', "").replace("\r", "").replace("\n", "")
            if isinstance(cat_list, list) and cat_list
            else ""
        )
        items.append((clean_name, group, ih_low))

    items.sort(key=lambda x: (x[0].lower(), x[2]))
    lines = ["#EXTM3U"]
    seen = set()
    for clean_name, group, ih_low in items:
        if ih_low in seen:
            continue
        seen.add(ih_low)
        attr = f' group-title="{group}"' if group else ""
        lines.append(f"#EXTINF:-1{attr},{clean_name}")
        lines.append(f"{base}/ace/getstream?infohash={ih_low}")
    return "\n".join(lines) + "\n"
