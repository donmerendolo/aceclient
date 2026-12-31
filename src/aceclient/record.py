"""Recording a channel for debugging (log.record): everything it does, kept for
its last log.record_minutes, in a folder of its own (docs/parones.md).

    <dir>/<YYYYmmdd-HHMMSS> <name> <id>/
        transport.acelive   the channel's transport file
        info.json           aceclient's version, the channel, the settings in use
        summary.json        how the whole session went, written as the channel closes
        seg-<YYYYmmdd-HHMMSS>/  one per minute (UTC), older ones deleted as new ones come:
            events.jsonl    a line per thing: every message to and from each peer
                            (handshakes included; a PIECE's header only), every
                            piece kept, every log line of the channel (debug too)
            pieces.bin      the pieces kept (content + signature), as they came
            out.ts          exactly what went out to the players, from where
                            the first one starts (the PAT before a keyframe)

Writing never stops the channel: it is done by a thread of its own, in order,
so a slow disk (a folder shared over 9p) never holds up the event loop. With more
than MAX_WAITING bytes waiting for the disk, what comes is left out until half of
it is written (a "gap" line in events.jsonl says so); an error (a full disk) ends
the recording. Either way with a warning, and the channel goes on."""

import contextlib
import dataclasses
import json
import logging
import math
import os
import re
import shutil
import tempfile
import time
import weakref

from . import about, config
from .config import cfg, state_path
from .net import hostport
from .wire import PIECE, PIECE_HEADER
from .writer import Writer

log = logging.getLogger("ace")

SEGMENT = 60.0  # seconds per segment folder
BUFFER = 1 << 20  # bytes each file holds in memory between writes to disk
# bytes waiting for the disk at most. Opening a channel downloads its whole
# start cushion at once, and each piece is written twice (pieces.bin, then
# out.ts): a 30 s cushion took over 100 MB in 5 s, which a disk shared over 9p
# wrote at 9 MB/s (Dec 2026): with 64 MB it didn't fit. Nor do three channels
# opening while the disk doesn't answer for 25 s, with 256 MB (Dec 2026): more
# would be too much memory for a small server, so that much is left out
MAX_WAITING = 256 << 20
EVENT_COST = 1024  # allowance for the queued callback, event dict and small fields
_open = weakref.WeakSet()  # the recordings going on
_files = set()  # the recordings with files open (the writer thread's only)


def flush():
    """What the recordings' files hold in memory, to disk: the writer runs it
    every second."""
    for r in list(_files):
        r.flush()


_writer = Writer("record", MAX_WAITING, flush)  # one for every recording


def settings_changed(changes):
    """A change to the settings file, applied while recording: info.json has the
    settings at the start, so each recording going on is told what changed."""
    for r in list(_open):
        r.write(kind="settings", changed={k: list(v) for k, v in changes.items()})


config.listeners.append(settings_changed)
config.debug_needed.append(lambda: bool(_open))


def wanted(content_id):
    """Whether log.record asks for this channel: "all", or an id or its start."""
    ids = [e for e in cfg.log.record if e]  # "" starts them all
    return any(e == "all" or content_id.startswith(e.lower()) for e in ids)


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
        self.gap = None  # since when what comes is left out, the disk being behind
        info = {  # the settings now, not when the thread gets to it
            "aceclient": about.version(),
            "commit": about.commit(),
            "content_id": t.content_id,
            "infohash": t.infohash.hex(),
            "name": t.name,
            "settings": dataclasses.asdict(cfg),
        }
        _writer.put(lambda: self.start(getattr(t, "raw", b""), info), 0)
        _open.add(self)
        log.warning(
            "%s: recording it in %s (its last %g min)",
            t.content_id[:8],
            self.dir,
            cfg.log.record_minutes,
        )

    def start(self, raw, info):
        try:
            os.makedirs(self.dir, exist_ok=True)
            with open(os.path.join(self.dir, "transport.acelive"), "wb") as f:
                f.write(raw)
            with open(os.path.join(self.dir, "info.json"), "w", encoding="utf-8") as f:
                json.dump(info, f, indent=1, default=str)
        except OSError as e:
            self.fail(e)

    def fail(self, e):
        self.broken = True
        self.shut()
        log.warning("recording stopped: %r", e)

    def segment(self, now):
        """The files of the current segment, starting a new one each SEGMENT
        seconds and deleting those older than the minutes kept."""
        if self.files and now - self.seg_start < SEGMENT:
            return self.files
        self.shut()
        # UTC also distinguishes the two occurrences of an hour when DST ends.
        name = "seg-" + time.strftime("%Y%m%d-%H%M%S", time.gmtime(now))
        path = os.path.join(self.dir, name)
        try:
            os.mkdir(path)
        except FileExistsError:  # reopened in the same second: offsets start at zero
            path = tempfile.mkdtemp(prefix=name + "-", dir=self.dir)
        # open for the whole minute, buffered, and flushed every second (see
        # flush): a recording cut short (aceclient killed) loses at most that and
        # what was still waiting. close() shuts them
        join = os.path.join
        self.files = {
            "events": open(  # noqa: SIM115
                join(path, "events.jsonl"), "a", buffering=BUFFER, encoding="utf-8"
            ),
            "pieces": open(join(path, "pieces.bin"), "ab", buffering=BUFFER),  # noqa: SIM115
            "out": open(join(path, "out.ts"), "ab", buffering=BUFFER),  # noqa: SIM115
        }
        _files.add(self)
        self.seg_start, self.offset = now, 0
        self.segments.append(path)
        while len(self.segments) > self.keep:
            shutil.rmtree(self.segments.pop(0), ignore_errors=True)
        return self.files

    def write(self, **event):
        """Queued for the writer thread, with the time it happened."""
        if self.broken:
            return
        now, data = time.time(), event.get("data")
        if self.gap is not None:
            if _writer.waiting > _writer.limit // 2:
                return
            secs, self.gap = round(now - self.gap, 1), None
            _writer.put(lambda: self.store(now, {"kind": "gap", "secs": secs}), 0)
            log.warning("recording again: %.1fs of it were left out", secs)
        # The wire body stays binary until written. A log character can occupy
        # up to four bytes in memory, even before JSON encoding.
        size = EVENT_COST + len(data or b"") + len(event.get("body", b""))
        size += 4 * len(event.get("text", ""))
        if not _writer.put(lambda: self.store(now, event), size):
            self.gap = now
            log.warning(
                "the disk can't keep up: the recording leaves out what comes "
                "until it does"
            )

    def store(self, now, event):
        if self.broken:
            return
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
            if (body := event.pop("body", None)) is not None:
                event["hex"] = body.hex()
            files["events"].write(json.dumps({"t": round(now, 6)} | event) + "\n")
        except OSError as e:
            self.fail(e)

    def wire(self, addr, direction, m, kind="msg"):
        """A message (or handshake) to or from a peer; a PIECE's header only."""
        body = m[:PIECE_HEADER] if kind == "msg" and m and m[0] == PIECE else m
        self.write(
            kind=kind,
            peer=hostport(addr),
            dir=direction,
            id=m[0] if kind == "msg" and m else None,
            size=len(m),
            body=body,
        )

    def piece(self, idx, ts, piece):
        """A piece kept."""
        self.write(kind="piece", index=idx, ts=ts, data=piece)

    def out(self, data):
        self.write(kind="out", data=data)

    def line(self, record):
        self.write(kind="log", level=record.levelname, text=record.getMessage())

    def close(self, summary=None):
        """Once what is waiting is written; summary: what goes in summary.json."""
        _open.discard(self)
        _writer.put(lambda: self.finish(summary), 0)

    def finish(self, summary):
        if summary is not None and not self.broken:
            path = os.path.join(self.dir, "summary.json")
            try:
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(summary, f, indent=1, default=str)
            except OSError as e:
                self.fail(e)
        self.shut()

    def flush(self):
        try:
            for f in (self.files or {}).values():
                f.flush()
        except OSError as e:
            self.fail(e)

    def shut(self):
        _files.discard(self)
        for f in (self.files or {}).values():
            with contextlib.suppress(OSError):
                f.close()
        self.files = None
