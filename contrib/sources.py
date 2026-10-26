"""Which channels come from which source: groups the channels aceclient knows of
(transport files in its state directory) by the key their emitter signs pieces
with, and adds the emitter addresses seen in the log, if given on stdin.

    sudo journalctl -u aceclient --no-pager -o cat \\
      | sudo -u aceclient /opt/aceclient/.venv/bin/python /opt/aceclient/contrib/sources.py

Channels signed with the same key come from the same emitter (or operator),
whatever they are called; a channel without a key can't be told apart that way.
"""

import collections
import hashlib
import json
import os
import re
import sys

from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from aceclient.transport import Transport

STATE = sys.argv[1] if len(sys.argv) > 1 else "/var/lib/aceclient"
# "<content id, 8 chars>: peer <ip>:<port> (the emitter, ..." in a channel's peer list
EMITTER = re.compile(r"\b([0-9a-f]{8}): peer ([0-9a-fA-F.:]+):(\d+) \(the emitter")


def key_of(t):
    if not t.pubkey:
        return "no key"
    der = t.pubkey.public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
    return hashlib.sha256(der).hexdigest()[:12]


def main():
    emitters = collections.defaultdict(set)  # content id prefix -> {"ip:port"}
    if not sys.stdin.isatty():
        for line in sys.stdin:
            if m := EMITTER.search(line):
                emitters[m[1]].add(f"{m[2]}:{m[3]}")
    try:
        with open(os.path.join(STATE, "peers.json"), encoding="utf-8") as f:
            good = json.load(f)  # infohash hex -> ["ip:port", ...]
    except (OSError, ValueError):
        good = {}

    groups = collections.defaultdict(list)
    folder = os.path.join(STATE, "transports")
    for name in sorted(os.listdir(folder)):
        try:
            with open(os.path.join(folder, name), "rb") as f:
                t = Transport(f.read())
        except (OSError, ValueError) as e:
            print(f"skipping {name}: {e}", file=sys.stderr)
            continue
        groups[key_of(t)].append(t)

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


if __name__ == "__main__":
    main()
