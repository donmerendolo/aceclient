import json
import logging
import sqlite3
import zlib
from types import SimpleNamespace

import fake
import pytest

from aceclient import about, collect
from aceclient.config import cfg


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(cfg.collect, "enabled", True)
    monkeypatch.setattr(cfg.collect, "db", str(tmp_path / "c.sqlite"))
    monkeypatch.setattr(collect, "_store", None)
    monkeypatch.setattr(collect, "_broken", False)

    def query(q):
        collect._writer.join()  # what was written so far is in
        return collect.store().db.execute(q).fetchall()

    yield query
    collect._writer.join()
    collect.shut()


def test_nothing_is_written_when_off(tmp_path, monkeypatch):
    monkeypatch.setattr(cfg.collect, "db", str(tmp_path / "c.sqlite"))
    monkeypatch.setattr(collect, "_store", None)
    collect.index(b"[]")
    assert not (tmp_path / "c.sqlite").exists()


def test_no_shared_memory_needed_so_a_folder_shared_over_9p_works(db, tmp_path):
    collect.index(b"[]")
    assert db("PRAGMA journal_mode") == [("delete",)]
    assert not (tmp_path / "c.sqlite-shm").exists()


def test_a_text_is_kept_whole_only_when_it_changed(db):
    collect.index(b"[1]")
    collect.index(b"[1]")
    collect.index(None, "TimeoutError()")
    collect.index(b"[2]")
    rows = db("SELECT error, body FROM index_snapshots ORDER BY rowid")
    assert [zlib.decompress(b) if b else b for _, b in rows] == [
        b"[1]",
        None,
        None,
        b"[2]",
    ]
    assert rows[2][0] == "TimeoutError()"
    collect.playlist("a", "x")
    collect.playlist("b", "x")  # another list: its own first time
    assert [b is not None for (b,) in db("SELECT body FROM lists")] == [True, True]


def test_what_peers_and_trackers_say_is_kept_as_given(db):
    ih = bytes(range(20))
    collect.announce(ih, "udp://t:1", 0.5, [("1.2.3.4", 80), ("0.0.0.0", 0)])
    collect.announce(ih, "udp://t:1", 10.0, None, "TimeoutError()")
    collect.pex(ih, ("5.6.7.8", 9), [("1.1.1.1", 2, b"x" * 20)])
    collect.node(
        SimpleNamespace(t=SimpleNamespace(infohash=ih)), ("5.6.7.8", 9), 2, 3021100, 2
    )
    collect.broadcast(
        SimpleNamespace(t=SimpleNamespace(infohash=ih)), ("5.6.7.8", 9), fake.BROADCAST
    )
    t = SimpleNamespace(content_id="c" * 40, infohash=ih)
    collect.channel(t, 100.0, 1.5, "closed: no viewers left")
    collect.transport(
        SimpleNamespace(**vars(t), raw=b"raw", pubkey=None, name="N", trackers=["u"])
    )
    collect.transport(  # the same file again: one row
        SimpleNamespace(**vars(t), raw=b"raw", pubkey=None, name="N", trackers=["u"])
    )
    a = db("SELECT source, peers, error FROM announces")
    assert a[0] == ("channel", '["1.2.3.4:80", "0.0.0.0:0"]', None)  # unfiltered
    assert a[1] == ("channel", None, "TimeoutError()")
    assert db("SELECT sender, peers FROM pex") == [("5.6.7.8:9", '["1.1.1.1:2"]')]
    assert db("SELECT peer, nt, v, platform FROM nodes") == [
        ("5.6.7.8:9", 2, 3021100, 2)
    ]
    assert db(
        "SELECT sender, origin, origin_id, kind, ttl, payload FROM broadcasts"
    ) == [("5.6.7.8:9", "10.0.0.1:8621", "ab" * 20, 4, 63, fake.BROADCAST.hex())]
    collect.unknown(
        SimpleNamespace(t=SimpleNamespace(infohash=ih)), ("5.6.7.8", 9), b"\x12abc"
    )
    assert db("SELECT peer, id, len, payload FROM unknown_msgs") == [
        ("5.6.7.8:9", 0x12, 4, b"abc".hex())
    ]
    assert db("SELECT video_after, end_ FROM channels") == [
        (1.5, "closed: no viewers left")
    ]
    assert len(db("SELECT * FROM transports")) == 1


SUMMARY = {
    "closed": 160.0,
    "got": 1000,
    "sent": 500,
    "stalls": 2,
    "stall_secs": 7.5,
    "repeats": 3,
    "remux_repeats": 1,
    "repeat_secs": 12.5,
}
TOTALS = "got, sent, stalls, stall_secs, repeats, remux_repeats, repeat_secs"


def test_a_closed_channels_totals_are_kept(db):
    t = SimpleNamespace(content_id="c" * 40, infohash=bytes(20))
    collect.channel(t, 100.0, 1.5, "closed", SUMMARY)
    collect.channel(t, 200.0, None, "closed")  # without them
    assert db(f"SELECT closed, {TOTALS} FROM channels WHERE opened = 100") == [
        (160.0, 1000, 500, 2, 7.5, 3, 1, 12.5)
    ]
    ((closed, *totals),) = db(
        f"SELECT closed, {TOTALS} FROM channels WHERE opened = 200"
    )
    assert closed > 200 and totals == [None] * 7


def test_a_database_from_before_the_totals_takes_them(db, tmp_path):
    old = sqlite3.connect(tmp_path / "c.sqlite")
    old.execute(
        "CREATE TABLE channels (opened REAL, closed REAL, content_id TEXT, "
        "infohash TEXT, video_after REAL, end_ TEXT)"
    )
    old.execute("INSERT INTO channels VALUES (1, 2, 'c', 'i', 0.5, 'closed')")
    old.commit()
    old.close()
    t = SimpleNamespace(content_id="c" * 40, infohash=bytes(20))
    collect.channel(t, 100.0, 1.5, "closed", SUMMARY)
    assert db("SELECT * FROM channels ORDER BY opened") == [
        (1, 2, "c", "i", 0.5, "closed", *[None] * 7),
        (100, 160, "c" * 40, "00" * 20, 1.5, "closed", 1000, 500, 2, 7.5, 3, 1, 12.5),
    ]
    migrated = [c[1:3] for c in db("PRAGMA table_info(channels)")]
    fresh = sqlite3.connect(":memory:")
    fresh.executescript(collect.SCHEMA)
    created = [c[1:3] for c in fresh.execute("PRAGMA table_info(channels)")]
    fresh.close()
    assert migrated == created  # rows go in by position: the same order in both


def test_how_the_video_went_is_kept(db):
    t = SimpleNamespace(infohash=bytes(20), content_len=1000, bitrate=500)
    collect.stall(t, 4.56789, 13, 14, "no peers")
    collect.output_event(t.infohash, "repeat", 2.5)
    collect.pace(t, 1.8, "first")
    collect.resolve("c" * 40, "s1.example", 0.25, 429, 30.0, "HTTPError()")
    assert db("SELECT secs, piece, went_on_at, cause FROM stalls") == [
        (4.568, 13, 14, "no peers")
    ]
    assert db("SELECT source, event, secs FROM output_events") == [
        ("channel", "repeat", 2.5)
    ]
    assert db("SELECT declared, measured, why FROM paces") == [(2.0, 1.8, "first")]
    assert db("SELECT host, status, retry_after, outcome FROM resolves") == [
        ("s1.example", 429, 30.0, "HTTPError()")
    ]


def test_a_database_from_before_gets_the_new_columns(tmp_path, monkeypatch):
    path = tmp_path / "c.sqlite"
    old = sqlite3.connect(path)
    old.execute(
        "CREATE TABLE nodes (at REAL, infohash TEXT, source TEXT, peer TEXT, nt INTEGER)"
    )
    old.execute("INSERT INTO nodes VALUES (1.0, 'ih', 'channel', '1.2.3.4:5', 1)")
    old.execute(
        "CREATE TABLE probes (at REAL, infohash TEXT, peer TEXT, secs REAL, "
        "ended TEXT, handshake TEXT, bitfield TEXT, have TEXT, myinfo TEXT, "
        "last_piece TEXT, counts TEXT)"
    )
    old.commit()
    old.close()
    store = collect.Store(str(path))
    collect.Store(str(path)).db.close()  # opened again: added once
    store.add("nodes", 2.0, "ih", "probe", "1.2.3.4:5", 2, 3021100, 2)
    store.add(
        "probes",
        2.0,
        "ih",
        "1.2.3.4:5",
        1.0,
        "probe over",
        None,
        None,
        None,
        None,
        None,
        None,
        "tracker",
        '{"hs": 0.2}',
    )
    rows = store.db.execute("SELECT nt, v, platform FROM nodes").fetchall()
    prows = store.db.execute("SELECT source, timings FROM probes").fetchall()
    store.db.close()
    assert rows == [(1, None, None), (2, 3021100, 2)]
    assert prows == [("tracker", '{"hs": 0.2}')]


def test_a_probe_says_so(db):
    token = collect.probing.set(True)
    try:
        collect.announce(bytes(20), "u", 1.0, [])
    finally:
        collect.probing.reset(token)
    assert db("SELECT source FROM announces") == [("probe",)]


def test_a_disk_error_stops_collecting_not_aceclient(db, monkeypatch, caplog):
    collect.store()

    def broken(*args):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(collect.Store, "add", broken)
    collect.index(None, "x")  # no exception
    collect._writer.join()
    assert collect.store() is None
    assert "collecting data stopped" in caplog.text


def test_somebody_reading_the_database_only_delays_the_rows(db, tmp_path, monkeypatch):
    collect.row("verdicts", 1.0, "a", 2.0, "live")
    assert db("SELECT count(*) FROM verdicts") == [(1,)]
    collect.store().db.execute("PRAGMA busy_timeout=0")  # tell it at once
    reader = sqlite3.connect(tmp_path / "c.sqlite", isolation_level=None, timeout=0)
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM verdicts").fetchall()
    for ih in "bc":
        collect.row("verdicts", 1.0, ih, 2.0, "live")
        collect._writer.join()  # tried, locked
    assert collect.active()
    reader.execute("COMMIT")
    collect._writer.join()
    assert reader.execute("SELECT count(*) FROM verdicts").fetchone() == (3,)
    # locked for good: given up on, and let go of
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM verdicts").fetchall()
    monkeypatch.setattr(collect, "MAX_LOCKED", 0.0)
    collect.row("verdicts", 1.0, "d", 2.0, "live")
    collect._writer.join()
    assert not collect.active()
    reader.execute("COMMIT")
    collect._writer.join()
    assert reader.execute("SELECT count(*) FROM verdicts").fetchone() == (3,)
    reader.close()


def test_a_probe_logs_nothing_but_errors():
    def rec(level):
        return logging.LogRecord("ace", level, "", 0, "x", None, None)

    assert collect.quiet(rec(logging.INFO))
    token = collect.probing.set(True)
    try:
        assert not collect.quiet(rec(logging.WARNING))
        assert collect.quiet(rec(logging.ERROR))
    finally:
        collect.probing.reset(token)


def test_writes_wait_for_the_disk_in_their_own_thread(db, monkeypatch):
    import threading

    collect.store()
    where, go = [], threading.Event()

    def slow(*row):
        go.wait(5)  # a slow disk
        where.append(threading.current_thread().name)

    monkeypatch.setattr(collect.Store, "add", lambda s, *row: slow(*row))
    collect.index(None, "x")  # returns at once, the disk still busy
    assert where == []
    go.set()
    collect._writer.join()
    assert where == ["collect"]


def test_probes_wait_for_the_lists_and_keep_the_index_as_it_was(db, monkeypatch):
    import asyncio

    from aceclient import playlist
    from aceclient import probe as probe_module

    class Done(Exception):
        pass

    seen, sleeps, real_sleep = [], [], asyncio.sleep
    rounds = iter([[], [("a", ("udp://t:1",))]])  # empty first, then one stream
    monkeypatch.setattr(playlist, "loaded", False)
    monkeypatch.setattr(probe_module, "probe_targets", lambda: next(rounds))
    monkeypatch.setattr(probe_module, "live_index", lambda: seen.append("index"))

    async def fake_probe(cid, trackers=None):
        seen.append((cid, trackers))

    async def sleep(secs):
        sleeps.append(secs)
        playlist.loaded = True
        await real_sleep(0)  # the probe's task runs
        if len(sleeps) == 4:  # the wait after the first round with channels
            raise Done

    monkeypatch.setattr(probe_module, "probe", fake_probe)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    with pytest.raises(Done):
        asyncio.run(probe_module.probes())
    # not loaded, then empty: a minute each, not a whole round (cfg.collect.every)
    assert sleeps[:2] == [60, 60]
    assert seen == ["index", ("a", ("udp://t:1",))]


def test_the_version_and_settings_in_use_are_kept_and_each_change(db, monkeypatch):
    collect.index(b"[]")  # opens the database
    (first,) = db("SELECT version, settings, git_commit FROM settings")
    assert first[0] == about.version() and first[2] == about.commit()
    assert json.loads(first[1])["stream.start_behind"] == cfg.stream.start_behind
    monkeypatch.setattr(cfg.stream, "start_behind", 12.0)  # as config.apply does
    collect.settings_changed({"stream.start_behind": (30.0, 12.0)})
    rows = db("SELECT settings FROM settings")
    assert [json.loads(s)["stream.start_behind"] for (s,) in rows][-1] == 12.0
    assert len(rows) == 2


def test_rows_are_on_disk_once_the_writer_has_caught_up(db, tmp_path):
    collect.row("verdicts", 1.0, "ih", 2.0, "live")
    db("SELECT 1")  # waits for the writer
    other = sqlite3.connect(tmp_path / "c.sqlite")  # sees only what was committed
    assert other.execute("SELECT verdict FROM verdicts").fetchall() == [("live",)]
    other.close()
