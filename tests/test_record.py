import json
import logging
import os
import re
from types import SimpleNamespace

from aceclient import record
from aceclient.config import cfg
from aceclient.record import Recorder, wanted

T = SimpleNamespace(
    content_id="1a2b3c4d" + "0" * 32,
    infohash=bytes(20),
    name="Test channel",
    raw=b"transport",
)


def test_which_channels_are_recorded(monkeypatch):
    monkeypatch.setattr(cfg.log, "record", [])
    assert not wanted(T.content_id)
    monkeypatch.setattr(cfg.log, "record", ["1A2B3C4D"])  # as /live shows it
    assert wanted(T.content_id) and not wanted("ff" + T.content_id[2:])
    monkeypatch.setattr(cfg.log, "record", [""])  # an entry left empty
    assert not wanted(T.content_id)
    monkeypatch.setattr(cfg.log, "record", ["all"])
    assert wanted("ff" * 20)


def read(*path, mode="rb"):
    with open(os.path.join(*path), mode) as f:
        return f.read()


def events(seg):
    with open(os.path.join(seg, "events.jsonl")) as f:
        return [json.loads(line) for line in f]


def test_everything_goes_in_and_only_the_last_minutes_stay(tmp_path, monkeypatch):
    monkeypatch.setattr(cfg.log, "record_dir", str(tmp_path))
    monkeypatch.setattr(cfg.log, "record_minutes", 1.0)  # two segments kept
    clock = [1_000_000.0]
    monkeypatch.setattr(record.time, "time", lambda: clock[0])
    r = Recorder(T)
    record._writer.join()  # written by its own thread
    assert read(r.dir, "transport.acelive") == b"transport"
    assert json.loads(read(r.dir, "info.json"))["name"] == "Test channel"
    for minute in range(4):
        clock[0] = 1_000_000.0 + 61 * minute
        piece_msg = bytes([0x07]) + bytes(18) + b"chunk data that isn't kept"
        r.wire(("192.0.2.1", 8621), "in", piece_msg)
        r.wire(("192.0.2.1", 8621), "out", b"\x13BitTorrent", kind="handshake")
        r.piece(100 + minute, 5.0, b"P" * 10)
        r.out(b"TS%d" % minute)
        r.line(
            logging.makeLogRecord(
                {"levelname": "DEBUG", "msg": "a %s", "args": ("line",)}
            )
        )
    r.close()
    record._writer.join()
    segs = sorted(p for p in os.listdir(r.dir) if p.startswith("seg-"))
    assert len(segs) == 2  # the older two were deleted as new ones came
    last = os.path.join(r.dir, segs[-1])
    got = events(last)
    msg, hs, piece, line = got
    assert msg["id"] == 0x07 and msg["size"] == 45 and len(msg["hex"]) == 2 * 19
    assert hs["kind"] == "handshake" and hs["id"] is None
    assert piece["index"] == 103 and piece["offset"] == 0 and piece["len"] == 10
    assert line == line | {"kind": "log", "level": "DEBUG", "text": "a line"}
    assert read(last, "pieces.bin") == b"P" * 10
    assert read(last, "out.ts") == b"TS3"


def test_same_clock_time_on_two_days_keeps_separate_pieces(tmp_path, monkeypatch):
    monkeypatch.setattr(cfg.log, "record_dir", str(tmp_path))
    monkeypatch.setattr(cfg.log, "record_minutes", 1500.0)
    now = 1_000_000.0
    r = Recorder(T, now=now)
    record._writer.join()
    for i in range(2):
        r.store(now + i * 86400, {"kind": "piece", "index": i, "data": bytes([i])})
    r.close()
    record._writer.join()
    assert r.segments[0] < r.segments[1]
    for i, seg in enumerate(r.segments):
        (e,) = events(seg)
        assert e["index"] == i and e["offset"] == 0
        assert read(seg, "pieces.bin") == bytes([i])


def test_a_disk_error_ends_the_recording_not_the_channel(tmp_path, monkeypatch):
    monkeypatch.setattr(cfg.log, "record_dir", str(tmp_path))
    r = Recorder(T)

    def full(*a, **k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(r, "segment", full)
    r.out(b"x")  # no exception
    record._writer.join()
    assert r.broken
    r.out(b"y")  # nothing more is tried


def test_the_session_summary_is_written_on_closing(tmp_path, monkeypatch):
    monkeypatch.setattr(cfg.log, "record_dir", str(tmp_path))
    summary = {"end": "closed: no viewers left", "got": 100, "ratio": None}
    r = Recorder(T, now=1_000_000.0)
    r.out(b"TS")
    r.close(summary)
    old = Recorder(T, now=1_000_001.0)
    old.close()  # without one
    record._writer.join()
    assert json.loads(read(r.dir, "summary.json")) == summary
    assert os.path.exists(os.path.join(r.dir, "info.json"))
    assert r.files is None and not r.broken
    assert os.listdir(old.dir) and "summary.json" not in os.listdir(old.dir)


def test_a_disk_error_never_breaks_closing_with_a_summary(
    tmp_path, monkeypatch, caplog
):
    monkeypatch.setattr(cfg.log, "record_dir", str(tmp_path))
    broken = Recorder(T, now=1_000_000.0)
    record._writer.join()
    broken.fail(OSError(28, "No space left on device"))
    broken.close({"got": 1})  # broken before: not tried
    late = Recorder(T, now=1_000_001.0)
    late.out(b"TS")
    record._writer.join()
    os.mkdir(os.path.join(late.dir, "summary.json"))  # can't be written
    late.close({"got": 1})
    record._writer.join()
    assert "summary.json" not in os.listdir(broken.dir)
    assert late.broken and late.files is None
    assert caplog.text.count("recording stopped") == 2
    assert "a write failed" not in caplog.text


def test_wire_and_log_data_count_against_the_recording_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(cfg.log, "record_dir", str(tmp_path))
    monkeypatch.setattr(record, "_writer", record.Writer("record", 4096))
    r = Recorder(T)
    r.wire(("192.0.2.1", 1), "in", bytes([5]) + bytes(5000))
    assert r.gap is not None
    r.gap = None
    r.line(logging.makeLogRecord({"levelname": "INFO", "msg": "x" * 5000}))
    assert r.gap is not None
    r.close()
    record._writer.join()


def test_a_slow_disk_never_holds_up_the_channel(tmp_path, monkeypatch, caplog):
    import threading

    monkeypatch.setattr(cfg.log, "record_dir", str(tmp_path))
    limit = 2 * record.EVENT_COST + 100
    monkeypatch.setattr(record, "_writer", record.Writer("record", limit))
    r = Recorder(T)
    go = threading.Event()
    real = r.store
    monkeypatch.setattr(r, "store", lambda *a: (go.wait(5), real(*a)))
    r.out(b"x" * 10)  # returns at once, the disk still busy
    r.out(b"y" * 60)
    assert not r.broken
    r.out(b"z" * 100)  # more than may wait: left out, and the channel goes on
    r.out(b"z")  # this too, until the disk has caught up
    assert not r.broken and caplog.text.count("can't keep up") == 1
    go.set()
    record._writer.join()
    r.out(b"w" * 10)
    r.close()
    record._writer.join()
    (seg,) = (d for d in os.listdir(r.dir) if d.startswith("seg-"))
    seg = os.path.join(r.dir, seg)
    with open(os.path.join(seg, "out.ts"), "rb") as f:
        assert f.read() == b"x" * 10 + b"y" * 60 + b"w" * 10
    with open(os.path.join(seg, "events.jsonl"), encoding="utf-8") as f:
        assert [json.loads(line)["kind"] for line in f] == ["gap"]


def test_the_folder_says_the_channel_with_safe_characters(tmp_path, monkeypatch):
    monkeypatch.setattr(cfg.log, "record_dir", str(tmp_path))
    t = SimpleNamespace(**{**vars(T), "name": ' ../Canal: Ñ "HD" / 1. '})
    r = Recorder(t, now=1_000_000.0)
    name = os.path.basename(r.dir)
    assert name.endswith(" _Canal_ Ñ _HD_ _ 1 1a2b3c4d")
    assert os.path.dirname(r.dir) == str(tmp_path)
    r.close()
    t.name = ""
    r = Recorder(t, now=1_000_000.0 + 1)
    assert re.fullmatch(r"\d{8}-\d{6} 1a2b3c4d", os.path.basename(r.dir))
    r.close()


def test_a_settings_change_while_recording_goes_in(tmp_path, monkeypatch):
    # info.json has the settings at the start; a change applied later is told
    monkeypatch.setattr(cfg.log, "record_dir", str(tmp_path))
    r = Recorder(T)
    record.settings_changed({"stream.start_behind": (30.0, 12.0)})
    r.close()
    record.settings_changed({"stream.start_behind": (12.0, 20.0)})  # not open now
    record._writer.join()
    (seg,) = [os.path.join(r.dir, d) for d in os.listdir(r.dir) if d.startswith("seg")]
    told = [e for e in events(seg) if e["kind"] == "settings"]
    assert [e["changed"] for e in told] == [{"stream.start_behind": [30.0, 12.0]}]


def test_reopening_in_the_same_second_still_records(tmp_path, monkeypatch):
    monkeypatch.setattr(cfg.log, "record_dir", str(tmp_path))
    monkeypatch.setattr(record.time, "time", lambda: 1_000_000.0)
    a = Recorder(T, now=1_000_000.0)
    a.out(b"first")
    a.close()
    b = Recorder(T, now=1_000_000.0)
    b.out(b"TS")
    b.close()
    record._writer.join()
    assert not b.broken
    assert read(a.segments[0], "out.ts") == b"first"
    assert read(b.segments[0], "out.ts") == b"TS"
