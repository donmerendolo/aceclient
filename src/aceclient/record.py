"""Recording a channel for debugging (log.record): everything it does, kept for
its last log.record_minutes, in a folder of its own (docs/parones.md).

    <dir>/<YYYYmmdd-HHMMSS> <name> <id>/
        transport.acelive   the channel's transport file
        info.json           aceclient's version, the channel, the settings in use
        seg-<HHMMSS>/       one per minute, the older ones deleted as new ones come:
            events.jsonl    a line per thing: every message to and from each peer
                            (handshakes included; a PIECE's header only), every
                            piece kept, every log line of the channel (debug too)
            pieces.bin      the pieces kept (content + signature), as they came
            out.ts          exactly what went out to the players

Writing never stops the channel: an error (a full disk) ends the recording,
with a warning, and the channel goes on."""

import contextlib
import dataclasses
import json
import logging
import math
import os
import re
import shutil
import time
from importlib.metadata import version

from .config import cfg, state_path
from .net import hostport

log = logging.getLogger("ace")

SEGMENT = 60.0  # seconds per segment folder
PIECE = 0x07
PIECE_HEADER = 1 + 8 + 8 + 2  # id, index, timestamp, chunk: the data isn't kept


def wanted(content_id):
    """Whether log.record asks for this channel: "all", or an id or its start."""
    return any(e == "all" or content_id.startswith(e.lower()) for e in cfg.log.record)


def base_dir():
    return cfg.log.record_dir or state_path("records") or "aceclient-records"


class Recorder:
    def __init__(self, t, now=None):
        now = time.time() if now is None else now
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now))
        # the name comes from the transport file: only safe characters, any OS
        name = re.sub(r"[^\w .-]+", "_", t.name)[:40].strip(" .")
        self.dir = os.path.join(
            base_dir(), " ".join(filter(None, (stamp, name, t.content_id[:8])))
        )
        self.keep = max(1, math.ceil(cfg.log.record_minutes * 60 / SEGMENT)) + 1
        self.segments, self.files, self.seg_start = [], None, None
        self.offset = 0  # bytes in this segment's pieces.bin
        self.broken = False
        try:
            os.makedirs(self.dir)
            with open(os.path.join(self.dir, "transport.acelive"), "wb") as f:
                f.write(getattr(t, "raw", b""))
            info = {
                "aceclient": version("aceclient-p2p"),
                "content_id": t.content_id,
                "infohash": t.infohash.hex(),
                "name": t.name,
                "settings": dataclasses.asdict(cfg),
            }
            with open(os.path.join(self.dir, "info.json"), "w") as f:
                json.dump(info, f, indent=1, default=str)
        except OSError as e:
            self.fail(e)
            return
        log.warning(
            "%s: recording it in %s (its last %g min)",
            t.content_id[:8],
            self.dir,
            cfg.log.record_minutes,
        )

    def fail(self, e):
        self.broken = True
        self.close()
        log.warning("recording stopped: %r", e)

    def segment(self, now):
        """The files of the current segment, starting a new one each SEGMENT
        seconds and deleting those older than the minutes kept."""
        if self.files and now - self.seg_start < SEGMENT:
            return self.files
        self.close()
        name = "seg-" + time.strftime("%H%M%S", time.localtime(now))
        path = os.path.join(self.dir, name)
        os.makedirs(path, exist_ok=True)
        # open for the whole minute, written as things happen, with no buffer
        # (by lines for the events): a recording cut short (aceclient killed)
        # keeps all it saw. close() shuts them
        join = os.path.join
        self.files = {
            "events": open(join(path, "events.jsonl"), "a", buffering=1),  # noqa: SIM115
            "pieces": open(join(path, "pieces.bin"), "ab", buffering=0),  # noqa: SIM115
            "out": open(join(path, "out.ts"), "ab", buffering=0),  # noqa: SIM115
        }
        self.seg_start, self.offset = now, 0
        self.segments.append(path)
        while len(self.segments) > self.keep:
            # shortcut: deletes on the event loop (a few files, ~1 min of video
            # each); move to a thread if it ever shows as a hiccup
            shutil.rmtree(self.segments.pop(0), ignore_errors=True)
        return self.files

    def write(self, **event):
        if self.broken:
            return
        now = time.time()
        try:
            data = event.pop("data", None)
            files = self.segment(now)
            if data is not None:
                if event["kind"] == "out":
                    files["out"].write(data)
                    return
                event |= {"offset": self.offset, "len": len(data)}
                files["pieces"].write(data)
                self.offset += len(data)
            files["events"].write(json.dumps({"t": round(now, 6)} | event) + "\n")
        except OSError as e:
            self.fail(e)

    def wire(self, addr, direction, m, kind="msg"):
        """A message (or handshake) to or from a peer; a PIECE's header only."""
        body = m[:PIECE_HEADER] if kind == "msg" and m[:1] == bytes([PIECE]) else m
        self.write(
            kind=kind,
            peer=hostport(addr),
            dir=direction,
            id=m[0] if kind == "msg" and m else None,
            size=len(m),
            hex=body.hex(),
        )

    def piece(self, idx, ts, piece):
        self.write(kind="piece", index=idx, ts=ts, data=piece)

    def out(self, data):
        self.write(kind="out", data=data)

    def line(self, record):
        self.write(kind="log", level=record.levelname, text=record.getMessage())

    def close(self):
        for f in (self.files or {}).values():
            with contextlib.suppress(OSError):
                f.close()
        self.files = None
