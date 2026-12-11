import json
import logging
import sqlite3
import struct
import zlib
from types import SimpleNamespace

import pytest

from aceclient import collect
from aceclient.bencode import bencode
from aceclient.config import cfg


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(cfg.collect, "enabled", True)
    monkeypatch.setattr(cfg.collect, "db", str(tmp_path / "c.sqlite"))
    monkeypatch.setattr(collect, "_store", None)
    monkeypatch.setattr(collect, "_broken", False)

    def query(q):
        collect._queue.join()  # what was written so far is in
        return collect.store().db.execute(q).fetchall()

    yield query
    if collect._store:
        collect._store.db.close()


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
    collect.node(SimpleNamespace(t=SimpleNamespace(infohash=ih)), ("5.6.7.8", 9), 2)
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
    assert db("SELECT peer, nt FROM nodes") == [("5.6.7.8:9", 2)]
    assert db("SELECT video_after, end_ FROM channels") == [
        (1.5, "closed: no viewers left")
    ]
    assert len(db("SELECT * FROM transports")) == 1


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
    collect._queue.join()
    assert collect.store() is None
    assert "collecting data stopped" in caplog.text


def msg(k, payload=b""):
    return bytes([k]) + payload


def test_what_a_peer_says_is_summed_up_bounded():
    h = collect.Heard()
    h.take(
        msg(0x14, b"\x00" + bencode({b"nt": 1, b"lsp": 59, b"v": 3012600, b"x": b"y"}))
    )
    bits = bytes([0b10100000])
    h.take(msg(5, struct.pack(">QI", 100, 4) + bits))
    for i in (101, 105, 103):
        h.take(msg(4, struct.pack(">Q", i)))
    h.take(msg(0x0B, bencode({b"r": 58})))
    h.take(msg(0x0B, bencode({b"r": 60})))
    h.take(msg(0x24, bytes(42) + b"\x04" + bytes(8) + b"d1:ai1ee"))
    h.take(msg(4, b"\x01"))  # too short: counted, not decoded
    h.take(msg(0x0B, b"not bencode"))
    h.take(msg(5, b"short"))
    assert h.handshake == {"nt": 1, "lsp": 59, "v": 3012600}
    assert h.bitfield == {"first": 100, "count": 4, "n": 2, "lo": 100, "hi": 102}
    assert h.have == {"n": 3, "lo": 101, "hi": 105}
    assert (h.myinfo["first_r"], h.myinfo["last_r"]) == (58, 60)
    assert h.last_piece["n"] == 1 and h.last_piece["last"].endswith(b"d1:ai1ee".hex())
    assert h.counts == {0x14: 1, 5: 2, 4: 4, 0x0B: 3, 0x24: 1}
    json.dumps(h.have)  # what is stored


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


def test_a_probe_keeps_only_whether_its_piece_was_whole_and_signed():
    t = SimpleNamespace(
        chunk_len=4, piece_len=10, n_chunks=3, verify=lambda p: p == b"0123456789"
    )
    peer, other = SimpleNamespace(forget=lambda idx: None, got_bytes=0), object()
    f = collect.Fetch(t)
    f.peer, f.idx = peer, 7
    assert not f.got_chunk(other, 7, 0, b"0123")  # not the peer asked
    assert not f.got_chunk(peer, 8, 0, b"0123")  # not the piece asked
    f.got_chunk(peer, 7, 2, b"89", ts=1000.0)
    f.got_chunk(peer, 7, 1, b"456")  # wrong size: dropped
    assert f.result is None and f.bytes() == 2
    f.got_chunk(peer, 7, 1, b"4567")
    f.got_chunk(peer, 7, 0, b"0123")
    assert f.result == ("whole", True) and f.made == 1000.0 and f.bytes() == 10
    assert peer.got_bytes == 10  # remembered as a good peer, as a channel's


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
    collect._queue.join()
    assert where == ["collect"]


def test_probes_wait_for_the_lists_and_keep_the_index_as_it_was(db, monkeypatch):
    import asyncio

    from aceclient import index, playlist

    class Done(Exception):
        pass

    seen, sleeps, real_sleep = [], [], asyncio.sleep
    rounds = iter([[], ["a"]])  # the lists loaded, but no channel in them yet
    monkeypatch.setattr(playlist, "loaded", False)
    monkeypatch.setattr(collect, "listed", lambda: next(rounds))
    monkeypatch.setattr(index, "live_index", lambda: seen.append("index"))

    async def probe(cid):
        seen.append(cid)

    async def sleep(secs):
        sleeps.append(secs)
        playlist.loaded = True
        await real_sleep(0)  # the probe's task runs
        if len(sleeps) == 4:  # the wait after the first round with channels
            raise Done

    monkeypatch.setattr(collect, "probe", probe)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    with pytest.raises(Done):
        asyncio.run(collect.probes())
    # not loaded, then empty: a minute each, not a whole round (cfg.collect.every)
    assert sleeps[:2] == [60, 60]
    assert seen == ["index", "a"]


def test_a_probe_is_a_channel_that_asks_for_one_piece_and_stops_there(monkeypatch):
    import time

    t = SimpleNamespace(
        infohash=bytes(20),
        content_id="ab" * 20,
        content_len=8,
        bitrate=8,
        piece_len=12,
        chunk_len=4,
        n_chunks=3,
        verify=lambda piece: True,
    )
    sw = collect.probe_swarm(t)
    asked = []
    monkeypatch.setattr(collect.Fetch, "ask", lambda f, p, i: asked.append((p, i)))
    a, b, c = (sw.peers.new_peer((x, 1), False) for x in "abc")
    a.request(5)  # a probe's peers ask for nothing themselves
    for p, have in ((a, 7), (b, 9), (c, 30)):
        sw.connected[p.addr] = p
        sw.recorder.wire(p.addr, "in", struct.pack(">BQ", 4, have))
    a.since = b.since = time.monotonic()  # c is still connecting
    sw.schedule()
    assert asked == [(b, 9)]  # the newest of the peers it can ask
    sw.fetch.peer = b
    del sw.connected[b.addr]  # it left without sending it: another one
    sw.schedule()
    assert asked[-1] == (a, 7)
    # the verdict is the channel's own: the one a viewer would get
    now = sw.opened_at + cfg.stream.start_deadline + 1
    assert sw.dead(now).startswith("no video within")
    sw.fetch.result = ("whole", True)
    assert sw.dead(now) == "got its piece"
