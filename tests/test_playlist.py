import pytest

from aceclient import playlist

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


def test_filter_off_serves_the_list_unchanged(monkeypatch, tmp_path):
    from aceclient.config import cfg

    f = tmp_path / "l.m3u"
    f.write_text(M3U)
    monkeypatch.setattr(cfg.playlists, "sources", {"l": str(f)})
    monkeypatch.setattr(cfg.playlists, "filter", False)
    monkeypatch.setattr(playlist, "live_index", lambda: pytest.fail("no index needed"))
    assert playlist.playlist("l") == M3U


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
