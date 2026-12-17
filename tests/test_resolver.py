import asyncio
import logging
import threading
import time
from pathlib import Path

import pytest

from aceclient import resolver as res
from aceclient.transport import (
    ResolveFailed,
    Transport,
    UnknownContentId,
    retry_after,
)
from aceclient.writer import state

A, B, C = "a" * 40, "b" * 40, "c" * 40


def test_outage_is_not_cached(monkeypatch):
    def down(cid):
        raise RuntimeError("cannot resolve (9 servers failed)")

    monkeypatch.setattr(res, "transport_for", down)
    assert res.resolver.infohash_of(A) is None
    assert res.resolver.infohashes == {}


def test_unknown_id_is_cached(monkeypatch):
    def unknown(cid):
        raise UnknownContentId(cid)

    monkeypatch.setattr(res, "transport_for", unknown)
    assert res.resolver.infohash_of(A) is None
    assert res.resolver.cached(A) == (True, None)  # not asked again for a while
    assert res.resolver.is_unknown(A)


def test_outage_pauses_resolving(monkeypatch):
    calls = []

    def down(cid):
        calls.append(cid)
        raise RuntimeError("cannot resolve (9 servers failed)")

    monkeypatch.setattr(res, "transport_for", down)
    assert res.resolver.resolve_all([A, B, C]) == {A: None, B: None, C: None}
    res.resolver.infohash_of("d" * 40)
    assert "d" * 40 not in calls  # paused after the failure


def test_same_id_resolved_once_across_lists(monkeypatch):
    import threading

    calls, gate = [], threading.Event()

    def slow(cid):
        calls.append(cid)
        gate.wait(2)
        raise UnknownContentId(cid)

    monkeypatch.setattr(res, "transport_for", slow)
    results = []
    threads = [
        threading.Thread(target=lambda: results.append(res.resolver.resolve_all([A])))
        for _ in range(5)
    ]
    for t in threads:
        t.start()
    gate.set()
    for t in threads:
        t.join()
    assert calls == [A]
    assert results == [{A: None}] * 5


def run_transports(monkeypatch, fake, listed):
    """Run keep_transports over listed ids with a fake transport_for, until
    fake.enough() says the test has seen enough. Asked here, in the event loop,
    between steps: not from the thread the fake runs in, which would stop it
    before keep_transports has handled what the fake returned or raised."""

    monkeypatch.setattr(res, "TRANSPORT_EVERY", 0.001)
    res.resolver.lists = {"l": {cid: f"Channel {cid[0]}" for cid in listed}}
    res.resolver.failures, res.resolver.said = 0, None
    fetched = set()
    monkeypatch.setattr(res, "have_transport", fetched.__contains__)

    async def run():
        monkeypatch.setattr(res, "transport_for", lambda cid: fake(cid, fetched))
        task = asyncio.create_task(res.resolver.keep_transports())
        while not fake.enough():  # noqa: ASYNC110 - the loop's view of the outcome
            await asyncio.sleep(0.001)
        task.cancel()

    asyncio.run(asyncio.wait_for(run(), 2))


def test_fetches_every_listed_transport(monkeypatch, caplog):
    asked = []

    raw = (Path(__file__).parent / "data" / "test.acelive").read_bytes()

    def fake(cid, fetched):
        asked.append(cid)
        if cid == B:
            raise UnknownContentId(cid)
        fetched.add(cid)
        return raw

    # C asked: A's and B's outcomes, asked one at a time before it, are handled
    fake.enough = lambda: len(asked) == 3
    with caplog.at_level(logging.INFO, logger="ace"):
        run_transports(monkeypatch, fake, [A, B, C])
    assert asked == [A, B, C]  # in order, once each
    lines = [r.getMessage() for r in caplog.records if "transport file of" in r.message]
    assert lines[0].startswith(
        f"transport file of {A[:8]} (l: Channel a): published as"
    )
    assert lines[0].endswith("; 2 left")
    assert (
        lines[1] == f"transport file of {B[:8]} (l: Channel b): no server knows it; "
        "asked again in 6 h; 1 left"
    )
    assert res.resolver.missing_transports() == []  # B is unknown: not asked again yet


def test_transports_back_off_as_asked(monkeypatch):
    def fake(cid, fetched):
        raise ResolveFailed("busy", retry_after=30.0)

    fake.enough = lambda: res.resolver.down_until > time.monotonic()
    run_transports(monkeypatch, fake, [A])
    # the server asked for 30s: neither the lists nor this ask before that
    assert res.resolver.down_until - time.monotonic() > 25
    assert res.resolver.infohash_of(B) is None


def test_retry_after():
    import email.message
    import urllib.error

    def err(code, value):
        h = email.message.Message()
        if value is not None:
            h["Retry-After"] = value
        return urllib.error.HTTPError("http://x", code, "", h, None)

    assert retry_after(err(429, "12")) == 12.0
    assert retry_after(err(503, "Wed, 21 Oct 2015 07:28:00 GMT")) is None
    assert retry_after(err(404, "12")) is None
    assert retry_after(ValueError()) is None


def test_lists_can_be_read_while_transports_are_fetched(monkeypatch):
    r = res.Resolver()
    monkeypatch.setattr(res, "have_transport", lambda cid: False)
    r.set_list("a", {f"{i:040x}": "x" for i in range(2000)})
    stop = threading.Event()

    def reading():  # what playlist() does from a thread
        n = 0
        while not stop.is_set():
            r.set_list("b", {f"{i:040x}": "y" for i in range(10**6, 10**6 + n)})
            n += 1

    th = threading.Thread(target=reading)
    th.start()
    try:
        for _ in range(100):
            assert len(r.missing_transports()) >= 2000
    finally:
        stop.set()
        th.join()


def test_fetching_transports_survives_a_bug(monkeypatch, caplog):
    from aceclient.config import cfg

    monkeypatch.setattr(res, "TRANSPORT_EVERY", 0.001)
    monkeypatch.setattr(cfg.playlists, "keep_transports", True)
    r = res.Resolver()
    calls = []

    async def run():
        done = asyncio.Event()

        async def step():
            calls.append(1)
            if len(calls) == 1:
                raise KeyError("a bug")
            if len(calls) == 3:
                done.set()

        r.fetch_next_transport = step
        task = asyncio.create_task(r.keep_transports())
        await done.wait()
        task.cancel()

    with caplog.at_level(logging.ERROR, logger="ace"):
        asyncio.run(asyncio.wait_for(run(), 2))
    assert "fetching transport files" in caplog.text


def test_unknown_ids_are_asked_again_less_and_less(monkeypatch):

    clock = [1e9]
    monkeypatch.setattr(res.time, "time", lambda: clock[0])
    r = res.resolver
    waits = []
    for _ in range(7):  # unknown, each time it is asked again
        waits.append(r.mark_unknown(A))
        clock[0] += waits[-1] + 1
    h = 3600
    assert waits == [6 * h, 12 * h, 24 * h, 48 * h, 96 * h, 7 * 24 * h, 7 * 24 * h]
    assert waits[-1] == res.UNKNOWN_MAX_WAIT
    assert not r.is_unknown(A) and r.cached(A) == (False, None)  # its time came


def test_unknown_ids_are_kept_across_restarts(monkeypatch, tmp_path):
    monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
    clock = [1e9]
    monkeypatch.setattr(res.time, "time", lambda: clock[0])
    clock[0] += res.resolver.mark_unknown(A) + 1
    res.resolver.mark_unknown(A)  # unknown again when asked again: 12 h now
    state.join()  # written by the state thread
    assert (tmp_path / "unknown.json").exists()
    again = res.Resolver()  # after a restart, the lists not filtered: nothing loads it
    assert again.is_unknown(A) and again.unknown[A][0] == 2
    assert again.missing_transports() == []
    clock[0] += 13 * 3600
    again.mark_unknown(A)  # the backoff goes on from where it was
    assert again.unknown[A][0] == 3


def test_a_damaged_unknown_file_is_ignored(monkeypatch, tmp_path, caplog):
    monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
    (tmp_path / "unknown.json").write_text('{"x": "nonsense"}')
    r = res.Resolver()
    r.load_unknown()
    assert r.unknown == {} and "ignoring" in caplog.text


def test_an_id_asked_twice_at_once_counts_once():
    r = res.resolver
    first = r.mark_unknown(A)  # the lists' answer
    again = r.mark_unknown(A)  # and the transport files', at the same time
    assert r.unknown[A][0] == 1 and again <= first


def test_transport_files_wait_for_ids_the_lists_are_resolving(monkeypatch):
    r = res.resolver
    r.lists = {"l": {A: "a", B: "b"}}
    monkeypatch.setattr(res, "have_transport", lambda cid: False)
    asked = []

    def fetch(cid):
        asked.append(cid)
        raise UnknownContentId(cid)

    monkeypatch.setattr(res, "transport_for", fetch)
    r.inflight[A] = object()  # the lists are asking about A
    asyncio.run(r.fetch_next_transport())
    assert asked == [B]


def test_one_backoff_for_the_lists_and_the_transport_files(monkeypatch):

    clock = [100.0]
    monkeypatch.setattr(res.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(res, "OUTAGE_BACKOFF", 60.0)
    monkeypatch.setattr(res, "OUTAGE_MAX_WAIT", 900.0)
    r = res.resolver
    pauses = []
    for _ in range(6):  # failing, whichever asks
        pauses.append(r.outage(RuntimeError("down")))
        clock[0] += pauses[-1] + 1
    assert pauses == [60, 120, 240, 480, 900, 900]
    r.answered()  # they answer again
    assert r.outage(RuntimeError("down")) == 60


def test_requests_failing_together_count_once(monkeypatch):
    r = res.resolver
    first = r.outage(RuntimeError("down"))
    again = r.outage(RuntimeError("down"))  # another request that was out
    assert r.failures == 1 and again <= first


def test_a_wait_asked_for_is_what_is_waited(monkeypatch):
    r = res.resolver
    assert r.outage(ResolveFailed("busy", retry_after=7.0)) == 7.0


@pytest.mark.parametrize("asked", ["inf", "99999999"])
def test_a_wait_asked_for_is_capped(monkeypatch, asked):
    # one answer must not stop resolving for good (the servers are plain HTTP)

    monkeypatch.setattr(res, "OUTAGE_MAX_WAIT", 900.0)
    pause = res.resolver.outage(ResolveFailed("busy", retry_after=float(asked)))
    assert pause == 900.0


def test_a_failure_while_filtering_lists_pauses_the_transport_files(monkeypatch):
    def down(cid):
        raise RuntimeError("cannot resolve (9 servers failed)")

    monkeypatch.setattr(res, "transport_for", down)
    res.resolver.infohash_of(A)
    assert res.resolver.failures == 1
    assert res.resolver.down_until > time.monotonic()  # shared by both


def test_kept_transports_win_over_cached_infohashes(monkeypatch, tmp_path):
    """An infohash cached by an older version (one computed another way) is
    worked out again from the kept transport file, even during an outage; an id
    without one keeps its cached infohash."""
    monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
    raw = (Path(__file__).parent / "data" / "test.acelive").read_bytes()
    (tmp_path / "transports").mkdir()
    (tmp_path / "transports" / f"{A}.acelive").write_bytes(raw)
    (tmp_path / "infohashes.json").write_text(
        f'{{"{A}": "{"0" * 40}", "{B}": "{"1" * 40}"}}'
    )
    r = res.Resolver()
    r.load_cache()
    r.pause(3600)  # the servers are down: a kept file is still read
    assert r.infohash_of(A) == Transport(raw).infohash.hex()
    assert r.infohash_of(B) == "1" * 40
    r.save_cache()  # and the cache file now holds the right one
    state.join()
    assert A in (tmp_path / "infohashes.json").read_text()
    assert "0" * 40 not in (tmp_path / "infohashes.json").read_text()


def test_backoff_never_overflows_after_many_failures():
    r = res.Resolver()
    r.failures = 5000
    assert r.outage(RuntimeError("down")) == res.OUTAGE_MAX_WAIT
    r.unknown[A] = [5000, 0.0]
    assert r.mark_unknown(A) == res.UNKNOWN_MAX_WAIT


def test_concurrent_mark_unknown_keeps_every_entry(monkeypatch, tmp_path):
    import json

    monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
    r = res.Resolver()
    ids = [f"{i:040x}" for i in range(20)]
    threads = [threading.Thread(target=r.mark_unknown, args=(cid,)) for cid in ids]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    state.join()
    saved = json.loads((tmp_path / "unknown.json").read_text(encoding="utf-8"))
    assert set(saved) == set(ids)


def test_unknown_cache_is_capped(monkeypatch):
    monkeypatch.setattr(res, "MAX_UNKNOWN", 5)
    r = res.Resolver()
    for i in range(10):
        r.mark_unknown(f"{i:040x}")
    assert len(r.unknown) == 5


def test_trackers_for_merges_kept_transports_sharing_an_infohash(monkeypatch):
    from types import SimpleNamespace

    r = res.Resolver()
    ih = "f" * 40
    r.infohashes[A] = (ih, 1.0)
    r.set_list("l", {B: "Ch B", C: "Ch C"})
    fake_files = {
        A: SimpleNamespace(
            infohash=bytes.fromhex(ih), trackers=["udp://t1:1", "udp://t2:1"]
        ),
        B: SimpleNamespace(
            infohash=bytes.fromhex(ih), trackers=["udp://t2:1", "udp://t3:1"]
        ),
        C: SimpleNamespace(
            infohash=bytes.fromhex("e" * 40), trackers=["udp://other:1"]
        ),
    }
    monkeypatch.setattr(res, "have_transport", lambda cid: cid in fake_files)
    monkeypatch.setattr(res, "transport_for", lambda cid: cid)
    monkeypatch.setattr(res, "Transport", lambda cid: fake_files[cid])
    assert r.trackers_for(ih) == ["udp://t1:1", "udp://t2:1", "udp://t3:1"]


def test_which_lists_have_an_infohash_follows_each_list_as_last_read():
    r = res.Resolver()
    r.set_list("a", {}, {"1" * 40, "2" * 40})
    r.set_list("c", {}, {"1" * 40})
    assert r.in_earlier_list("1" * 40, "b")
    assert not r.in_earlier_list("1" * 40, "a")  # not before itself
    r.set_list_infohashes("a", {"2" * 40})  # read again: "1" is gone from it
    assert not r.in_earlier_list("1" * 40, "b")
    assert r.in_earlier_list("1" * 40, "d")
    r.drop_list("c")
    assert r.all_list_infohashes() == {"2" * 40}
    r.keep_lists([])
    assert r.in_lists == {} and r.list_infohashes == {}
