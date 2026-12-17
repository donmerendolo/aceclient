"""Which entries of the configured lists are the same stream: the same content id,
or different ones (or a bare infohash) that come to the same infohash. Reads the
lists in [playlists] sources, and the ones named after the config file (for
lists reached through [playlists] pattern), and works the ids out from what aceclient already
keeps (transport files, infohashes.json): it asks no server, so an id aceclient
hasn't resolved yet shows as such.

    sudo -u aceclient env STATE_DIRECTORY=/var/lib/aceclient \\
      /opt/aceclient/.venv/bin/python /opt/aceclient/contrib/same_stream.py \\
      /etc/aceclient/config.toml [LIST NAME ...]
"""

import collections
import signal
import sys

from aceclient.config import ConfigFile, apply, cfg
from aceclient.playlist import (
    CONTENT_ID,
    INFOHASH,
    entries,
    read_source,
    source_of,
    title,
)
from aceclient.resolver import resolver
from aceclient.transport import Transport, have_transport, transport_for


def known_infohash(cid):
    """The infohash of a content id from what is kept on disk; None if not yet."""
    hit, infohash = resolver.cached(cid)
    if hit:
        return infohash
    if have_transport(cid):
        try:
            return Transport(transport_for(cid)).infohash.hex()
        except ValueError:
            return None
    return None


def groups(lists, infohash_of):
    """{infohash: [(list, name, content id or None)]} for the infohashes more than
    one entry comes to (keyed by the content id instead while it isn't resolved
    yet: the same id is the same stream all the same), and how many entries
    aren't resolved yet."""
    by_ih, unresolved = collections.defaultdict(list), 0
    for name, text in lists:
        for lines, url in entries(text)[1]:
            if m := INFOHASH.search(url):
                cid, infohash = None, m.group(1).lower()
            elif m := CONTENT_ID.search(url):
                cid = m.group(1).lower()
                infohash = infohash_of(cid)
            else:
                continue  # not an Ace channel
            unresolved += infohash is None
            by_ih[infohash or cid].append((name, title(lines), cid))
    return {ih: e for ih, e in by_ih.items() if len(e) > 1}, unresolved


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    apply(ConfigFile(sys.argv[1]).read(), started=False)
    resolver.load_cache()
    lists = []
    for name in sorted(set(cfg.playlists.sources) | set(sys.argv[2:])):
        if (source := source_of(name)) is None:
            print(
                f"skipping {name}: not in sources, nor a name the pattern takes",
                file=sys.stderr,
            )
            continue
        try:
            lists.append((name, read_source(source)))
        except (OSError, ValueError) as e:
            print(f"skipping {name}: {e!r}", file=sys.stderr)
    if not lists:
        sys.exit("no lists read: name the ones you use through the pattern")
    same, unresolved = groups(lists, known_infohash)
    for infohash, found in sorted(same.items(), key=lambda kv: -len(kv[1])):
        ids = {cid for _, _, cid in found}
        if infohash in ids:
            how = f"id {infohash[:8]}, not resolved yet"
        elif len(ids) == 1 and None not in ids:
            how = f"infohash {infohash[:8]}, the same content id"
        else:
            how = f"infohash {infohash[:8]}"
        print(f"== {len(found)} entries: {how}")
        for lst, shown, cid in found:
            print(f"   {lst:<16} {cid[:8] if cid else 'infohash':<8}  {shown}")
        print()
    print(f"{len(same)} streams listed more than once", end="")
    print(f"; {unresolved} entries not resolved yet" if unresolved else "")


if __name__ == "__main__":
    if hasattr(signal, "SIGPIPE"):
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)  # `| less`, quit: no traceback
    main()
