"""What a recording ([log] record, docs/parones.md) holds, minute by minute:

    uv run python contrib/record_summary.py <recording folder>

For each minute kept: its messages by peer and kind, the pieces kept (their
numbers and from when the emitter made them), the bytes that went out to the
players, and its warnings."""

import collections
import glob
import json
import os
import sys
import time

NAMES = {
    0x00: "CHOKE", 0x01: "UNCHOKE", 0x02: "INTERESTED", 0x03: "NOT_INTERESTED",
    0x04: "HAVE", 0x05: "BITFIELD", 0x06: "REQUEST", 0x07: "PIECE", 0x08: "CANCEL",
    0x0A: "LOST", 0x0B: "MYINFO", 0x0C: "PEERS", 0x0D: "CLOSE", 0x0E: "HP_REQUEST",
    0x14: "EXTEND", 0x22: "PING", 0x23: "PONG", 0x24: "BROADCAST_V2", 0x26: "GET_PEERS",
}  # fmt: skip


def clock(t):
    return time.strftime("%H:%M:%S", time.localtime(t))


def summary(folder):
    with open(os.path.join(folder, "info.json")) as f:
        info = json.load(f)
    print(
        f"{info['name'].strip()}  {info['content_id']}  aceclient {info['aceclient']}"
    )
    for seg in sorted(glob.glob(os.path.join(folder, "seg-*"))):
        with open(os.path.join(seg, "events.jsonl")) as f:
            events = [json.loads(line) for line in f if line.strip()]
        if not events:
            continue
        out = os.path.getsize(os.path.join(seg, "out.ts"))
        print(f"\n{clock(events[0]['t'])} - {clock(events[-1]['t'])}: {out} bytes out")
        per_peer = collections.defaultdict(collections.Counter)
        for e in events:
            if e["kind"] in ("msg", "handshake"):
                name = NAMES.get(e["id"], hex(e["id"])) if e["id"] is not None else "HS"
                per_peer[e["peer"]][f"{e['dir']} {name}"] += 1
        for peer, counts in sorted(per_peer.items()):
            print(
                f"  {peer}: " + ", ".join(f"{n} {k}" for k, n in sorted(counts.items()))
            )
        pieces = [e for e in events if e["kind"] == "piece"]
        if pieces:
            first, last = pieces[0], pieces[-1]
            print(
                f"  {len(pieces)} pieces, {first['index']} to {last['index']}, made"
                f" {clock(first['ts'])} to {clock(last['ts'])} by the emitter's clock"
            )
        for e in events:
            if e["kind"] == "log" and e["level"] in ("WARNING", "ERROR"):
                print(f"  {clock(e['t'])} {e['text']}")


if __name__ == "__main__":
    summary(sys.argv[1])
