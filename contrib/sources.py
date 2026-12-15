"""Which channels come from which source.

The name a channel has in its transport file is the one its publisher gave it
when it started the stream (it usually carries their tag, such as a
domain like "emisor.example" or a slogan); the name in an M3U is whatever the list's
author chose. Given a listing of the lists on stdin (lines "<content id>  <name>",
under "<list>: ..." headers, as `acemaster list -a` prints), this prints, per
list, both names and the publisher's tag, and how many channels of each list
come from each publisher. Emitter addresses seen in aceclient's log, if the log
is on stdin too, are added.

    { acemaster list -a; sudo journalctl -u aceclient --no-pager -o cat; } \\
      | sudo -u aceclient /opt/aceclient/.venv/bin/python /opt/aceclient/contrib/sources.py

Without a listing, channels are grouped by the key their emitter signs with
(the same key: the same stream, published again under another content id).
"""

import collections
import hashlib
import itertools
import json
import os
import re
import shutil
import signal
import sys
import textwrap

from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from aceclient.transport import Transport

STATE = sys.argv[1] if len(sys.argv) > 1 else "/var/lib/aceclient"
# "<content id, 8 chars>: peer <ip>:<port> (the emitter, ..." in a channel's peer list
EMITTER = re.compile(r"\b([0-9a-f]{8}): peer ([0-9a-fA-F.:]+):(\d+) \(the emitter")
LIST = re.compile(r"^(\S+): \d+ ")  # a list's header
ENTRY = re.compile(r"^\s+([0-9a-f]{40})\s+(.*?)\s*$")  # a channel in it
DOMAIN = re.compile(r"\b([a-z0-9-]+\.[a-z]{2,})\b", re.IGNORECASE)
# domains every publisher mentions: not a tag
COMMON = {"x.com", "t.me", "ipfs.io", "github.com", "youtube.com", "telegram.me"}


def tag_of(name):
    """The publisher's tag in a channel's own name, if it has one."""
    if "-->" in name:
        return name.split("-->", 1)[1].strip()
    for d in DOMAIN.findall(name.lower()):
        if d not in COMMON:
            return d
    return "-"


def key_of(t):
    if not t.pubkey:
        return "no key"
    der = t.pubkey.public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
    return hashlib.sha256(der).hexdigest()[:12]


def main():
    emitters = collections.defaultdict(set)  # content id prefix -> {"ip:port"}
    listed = []  # (list, content id, name in the list)
    current = "?"
    if not sys.stdin.isatty():
        for line in sys.stdin:
            if m := EMITTER.search(line):
                emitters[m[1]].add(f"{m[2]}:{m[3]}")
            elif m := LIST.match(line):
                current = m[1]
            elif m := ENTRY.match(line):
                listed.append((current, m[1], m[2]))
    try:
        with open(os.path.join(STATE, "peers.json"), encoding="utf-8") as f:
            good = json.load(f)  # infohash hex -> ["ip:port", ...]
    except (OSError, ValueError):
        good = {}

    groups = collections.defaultdict(list)
    known = {}  # content id -> Transport
    folder = os.path.join(STATE, "transports")
    for name in sorted(os.listdir(folder)):
        try:
            with open(os.path.join(folder, name), "rb") as f:
                t = Transport(f.read())
        except (OSError, ValueError) as e:
            print(f"skipping {name}: {e}", file=sys.stderr)
            continue
        # the content id lists use is the one aceclient asked for: the file's name
        # (not a hash of the file's content)
        t.content_id = name.removesuffix(".acelive")
        groups[key_of(t)].append(t)
        known[t.content_id] = t
    if listed:
        return by_list(listed, known, emitters)

    for key, chans in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        seen = sorted({a for t in chans for a in emitters.get(t.content_id[:8], ())})
        hosts = sorted({a.rsplit(":", 1)[0] for a in seen})
        trackers = collections.Counter(u for t in chans for u in t.trackers)
        print(f"== key {key}: {len(chans)} channels")
        print(f"   emitters seen: {', '.join(hosts) or '-'}")
        print(f"   trackers: {', '.join(u for u, _ in trackers.most_common(3))}")
        for t in sorted(chans, key=lambda t: t.name.lower()):
            mine = sorted(emitters.get(t.content_id[:8], ()))
            peers = good.get(t.infohash.hex(), [])
            print(
                f"   {t.content_id[:8]}  {t.name.strip()[:60]:<60}"
                f"  {t.bitrate * 8 // 1000:>5} kbps"
                f"  emitter {', '.join(mine) or '-':<22}"
                f"  peers kept {len(peers)}"
            )
        print()


def table(rows, fixed, rule="─"):
    """Rows of cells as a table no wider than the terminal: the columns of width
    None share what's left, and cells wrap onto as many lines as they need."""
    width = shutil.get_terminal_size((100, 24)).columns
    gap = 2
    free = width - sum(w or 0 for w in fixed) - gap * (len(fixed) - 1)
    flex = sum(w is None for w in fixed)
    widths = [w or max(12, free // flex) for w in fixed]
    out = []
    for row in rows:
        cells = [
            [ln for part in str(c).split("\n") for ln in textwrap.wrap(part, w) or [""]]
            for c, w in zip(row, widths, strict=True)
        ]
        for line in itertools.zip_longest(*cells, fillvalue=""):
            out.append(
                (" " * gap)
                .join(f"{c:<{w}}" for c, w in zip(line, widths, strict=True))
                .rstrip()
            )
        out.append(rule * min(width, sum(widths) + gap * (len(widths) - 1)))
    return "\n".join(out)


def by_list(listed, known, emitters):
    origins = collections.defaultdict(collections.Counter)  # list -> {tag: n}
    rows = collections.defaultdict(list)  # list -> table rows
    for lst, cid, shown in listed:
        t = known.get(cid)
        own = t.name.strip() if t else "(not resolved yet)"
        origins[lst][tag_of(own) if t else "?"] += 1
        seen = "\n".join(sorted(emitters.get(cid[:8], ()))) or "-"
        rows[lst].append((cid[:8], shown, own, seen))
    head = ("id", "name in the list", "publisher's name", "emitter seen")
    fixed = (8, None, None, 21)  # an "ip:port" fits 21
    for lst, body in rows.items():
        print(f"\n== {lst}: {len(body)} channels")
        print(table([head], fixed, "═"))
        print(table(body, fixed))
    print("\n== where each list's channels come from")
    print("   (publisher's tag, guessed from the name it gave the channel)")
    for lst, tags in origins.items():
        print(f"   {lst}: " + ", ".join(f"{t} {n}" for t, n in tags.most_common()))


if __name__ == "__main__":
    if hasattr(signal, "SIGPIPE"):
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)  # `| less`, quit: no traceback
    main()
