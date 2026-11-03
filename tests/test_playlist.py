import asyncio
import logging
import time
from pathlib import Path

import pytest

from aceclient import playlist
from aceclient import resolver as res
from aceclient.transport import ResolveFailed, UnknownContentId, retry_after

A, B, C = "a" * 40, "b" * 40, "c" * 40
LIVE_A, LIVE_C = "1" * 40, "3" * 40

M3U = f"""#EXTM3U x-tvg-url="guide"
#EXTINF:-1 tvg-id="a",Channel A
http://host:6878/ace/getstream?id={A.upper()}
#EXTINF:-1,Channel B (not live)
acestream://{B}
#EXTINF:-1,Channel C by infohash
http://host:6878/ace/getstream?infohash={LIVE_C}
#EXTINF:-1,Not Ace
http://example.com/stream.m3u8
#EXTINF:-1,Dead by infohash
http://host:6878/ace/getstream?infohash={"9" * 40}
"""


@pytest.fixture(autouse=True)
def fresh_resolver(monkeypatch):
    r = res.Resolver()
    r.load_cache = r.save_cache = lambda: None
    monkeypatch.setattr(playlist, "resolver", r)
    monkeypatch.setattr(res, "resolver", r)
    return r


def test_keeps_live_and_non_ace(monkeypatch):
    monkeypatch.setattr(playlist, "live_index", lambda: {LIVE_A: {}, LIVE_C: {}})
    monkeypatch.setattr(playlist.resolver, "infohash_of", {A: LIVE_A, B: "2" * 40}.get)
    assert playlist.live_only(M3U, "t") == (
        '#EXTM3U x-tvg-url="guide"\n'
        '#EXTINF:-1 tvg-id="a",Channel A\n'
        f"http://host:6878/ace/getstream?id={A.upper()}\n"
        "#EXTINF:-1,Channel C by infohash\n"
        f"http://host:6878/ace/getstream?infohash={LIVE_C}\n"
        "#EXTINF:-1,Not Ace\n"
        "http://example.com/stream.m3u8\n"
    )


def test_unfiltered_without_index(monkeypatch):
    monkeypatch.setattr(playlist, "live_index", lambda: None)
    assert playlist.live_only(M3U, "t") == M3U


def test_outage_is_not_cached(monkeypatch):
    def down(cid):
        raise RuntimeError("cannot resolve (9 servers failed)")

    monkeypatch.setattr(res, "transport_for", down)
    assert playlist.resolver.infohash_of(A) is None
    assert playlist.resolver.infohashes == {}


def test_unknown_id_is_cached(monkeypatch):
    def unknown(cid):
        raise UnknownContentId(cid)

    monkeypatch.setattr(res, "transport_for", unknown)
    assert playlist.resolver.infohash_of(A) is None
    assert playlist.resolver.infohashes[A][0] is None


def test_filter_off_serves_the_list_unchanged(monkeypatch, tmp_path):
    from aceclient.config import cfg

    f = tmp_path / "l.m3u"
    f.write_text(M3U)
    monkeypatch.setattr(cfg.playlists, "sources", {"l": str(f)})
    monkeypatch.setattr(cfg.playlists, "filter", False)
    monkeypatch.setattr(playlist, "live_index", lambda: pytest.fail("no index needed"))
    assert playlist.playlist("l") == M3U


def test_outage_pauses_resolving(monkeypatch):
    calls = []

    def down(cid):
        calls.append(cid)
        raise RuntimeError("cannot resolve (9 servers failed)")

    monkeypatch.setattr(res, "transport_for", down)
    assert playlist.resolver.resolve_all([A, B, C]) == {A: None, B: None, C: None}
    playlist.resolver.infohash_of("d" * 40)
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
        threading.Thread(
            target=lambda: results.append(playlist.resolver.resolve_all([A]))
        )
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
    """Run keep_transports over listed ids with a fake transport_for, which returns
    True once the test has seen enough."""
    from aceclient.config import cfg

    monkeypatch.setattr(cfg.playlists, "transport_every", 0.001)
    playlist.resolver.lists = {"l": {cid: f"Channel {cid[0]}" for cid in listed}}
    playlist.resolver.failures, playlist.resolver.said = 0, None
    fetched = set()
    monkeypatch.setattr(res, "have_transport", fetched.__contains__)

    async def run():
        done = asyncio.Event()

        def call(cid):
            try:
                return fake(cid, fetched)
            finally:
                if fake.enough(fetched):
                    done.set()

        monkeypatch.setattr(res, "transport_for", call)
        task = asyncio.create_task(playlist.resolver.keep_transports())
        await done.wait()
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

    fake.enough = lambda fetched: len(asked) == 3
    with caplog.at_level(logging.INFO, logger="ace"):
        run_transports(monkeypatch, fake, [A, B, C])
    assert asked == [A, B, C]  # in order, once each
    lines = [r.getMessage() for r in caplog.records if "transport file of" in r.message]
    assert lines[0].startswith(
        f"transport file of {A[:8]} (l: Channel a): published as"
    )
    assert lines[0].endswith("; 2 left")
    assert (
        lines[1]
        == f"transport file of {B[:8]} (l: Channel b): no server knows it; 1 left"
    )
    assert (
        playlist.resolver.missing_transports() == []
    )  # B is unknown: not asked again yet


def test_transports_back_off_as_asked(monkeypatch):
    def fake(cid, fetched):
        raise ResolveFailed("busy", retry_after=30.0)

    fake.enough = lambda fetched: True
    run_transports(monkeypatch, fake, [A])
    # the server asked for 30s: neither the lists nor this ask before that
    assert playlist.resolver.down_until - time.monotonic() > 25
    assert playlist.resolver.infohash_of(B) is None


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


def test_a_channel_is_logged_with_its_list_and_name(monkeypatch, tmp_path):
    from aceclient.config import cfg

    f = tmp_path / "l.m3u"
    f.write_text(
        M3U + f'#EXTINF:-1 tvg-name="X, Y",Name, with comma\nacestream://{C}\n'
    )
    monkeypatch.setattr(cfg.playlists, "sources", {"mine": str(f)})
    monkeypatch.setattr(cfg.playlists, "filter", False)
    playlist.playlist("mine")
    assert playlist.resolver.lists["mine"][A] == "Channel A"
    assert playlist.resolver.where(C) == "mine: Name, with comma"
    playlist.resolver.set_list("other", {C: "C again"})
    assert playlist.resolver.where(C) == "mine: Name, with comma, and 1 more lists"
    # a list read again without an id, or no longer configured: gone from both
    playlist.resolver.set_list("other", {})
    assert playlist.resolver.where(C) == "mine: Name, with comma"
    playlist.resolver.keep_lists({})
    assert playlist.resolver.listed() == set()
