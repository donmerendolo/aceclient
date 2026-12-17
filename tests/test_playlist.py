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
    monkeypatch.setattr(cfg.playlists, "deduplicate", False)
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
    monkeypatch.setattr(cfg.playlists, "deduplicate", False)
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


@pytest.mark.parametrize(
    "name",
    [
        "../x",
        "a/b",
        "a.b",
        "%2e%2e",
        "a?b",
        "a#b",
        "a:b",
        "a@b",
        "",
        "-a",
        "x" * 65,
        "ñ",
        "a b",
        "a\nb",
    ],
)
def test_the_pattern_takes_only_plain_names(monkeypatch, name):
    from aceclient.config import cfg

    monkeypatch.setattr(cfg.playlists, "pattern", "http://127.0.0.1:10000/{name}.m3u")
    monkeypatch.setattr(playlist, "http_get", lambda *a, **k: pytest.fail("fetched"))
    assert playlist.playlist(name) is None


def test_a_name_through_the_pattern_is_fetched_and_kept_warm(monkeypatch):
    from aceclient.config import cfg

    monkeypatch.setattr(cfg.playlists, "pattern", "http://127.0.0.1:10000/{name}.m3u")
    monkeypatch.setattr(cfg.playlists, "sources", {"own": "http://elsewhere/x.m3u"})
    monkeypatch.setattr(cfg.playlists, "filter", False)
    monkeypatch.setattr(cfg.playlists, "deduplicate", False)
    monkeypatch.setattr(playlist, "patterned", set())
    asked = []
    monkeypatch.setattr(
        playlist, "http_get", lambda url, *a, **k: asked.append(url) or M3U.encode()
    )
    assert playlist.playlist("ipfs-2_B") == M3U
    assert playlist.playlist("own") == M3U  # its own entry goes first
    assert asked == ["http://127.0.0.1:10000/ipfs-2_B.m3u", "http://elsewhere/x.m3u"]
    assert playlist.patterned == {"ipfs-2_B"}


def test_a_name_the_source_lacks_is_a_404(monkeypatch):
    import asyncio
    import urllib.error

    from netutil import connect, free_port

    from aceclient import server
    from aceclient.config import cfg

    monkeypatch.setattr(cfg.playlists, "pattern", "http://127.0.0.1:10000/{name}.m3u")
    monkeypatch.setattr(playlist, "patterned", set())

    def missing(url, *a, **k):
        raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)

    monkeypatch.setattr(playlist, "http_get", missing)
    monkeypatch.setattr(cfg.server, "port", free_port())
    monkeypatch.setattr(cfg.server, "bind", "127.0.0.1")

    async def run():
        task = asyncio.create_task(server.serve_http())
        try:
            r, w = await connect(cfg.server.port)
            w.write(b"GET /ace/playlist/nope.m3u HTTP/1.1\r\n\r\n")
            line = await r.readline()
            w.close()
            return line
        finally:
            task.cancel()

    assert asyncio.run(run()).startswith(b"HTTP/1.1 404")
    assert playlist.patterned == set()  # not kept warm: it doesn't exist


@pytest.mark.parametrize(
    "pattern",
    [
        "http://{name}.example/x.m3u",  # the host would be the name
        "http://127.0.0.1/x.m3u",  # no {name}
        "http://127.0.0.1/{name}/{name}.m3u",
        "file:///srv/{name}.m3u",
    ],
)
def test_bad_patterns_are_refused(pattern):
    from aceclient.config import Settings, validate

    s = Settings()
    s.playlists.pattern = pattern
    with pytest.raises(ValueError, match=r"playlists\.pattern"):
        validate(s)


def test_patterned_names_and_local_playlist_size_are_bounded(monkeypatch, tmp_path):
    from aceclient.config import cfg

    monkeypatch.setattr(cfg.playlists, "pattern", "http://127.0.0.1:10000/{name}.m3u")
    monkeypatch.setattr(cfg.playlists, "filter", False)
    monkeypatch.setattr(cfg.playlists, "deduplicate", False)
    monkeypatch.setattr(playlist, "patterned", set())
    monkeypatch.setattr(playlist, "MAX_PATTERNED", 3)
    monkeypatch.setattr(playlist, "http_get", lambda *a, **k: M3U.encode())
    for i in range(6):
        playlist.playlist(f"list{i}")
    assert len(playlist.patterned) == 3

    big = tmp_path / "big.m3u"
    big.write_bytes(b"x" * 64)
    monkeypatch.setattr(playlist, "MAX_BODY", 32)
    monkeypatch.setattr(cfg.playlists, "sources", {"big": str(big)})
    with pytest.raises(ValueError, match="over 32 bytes"):
        playlist.playlist("big")


def test_deduplicate_drops_same_infohash_within_and_across_lists_alphabetically(
    monkeypatch, tmp_path
):
    from aceclient.config import cfg

    a_dup = "d" * 40
    ih_shared = "1" * 40
    ih_only_b = "2" * 40
    list_a = tmp_path / "a.m3u"
    list_b = tmp_path / "b.m3u"
    list_a.write_text(
        "#EXTM3U\n"
        f"#EXTINF:-1,Ch 1 first\nacestream://{A}\n"
        f"#EXTINF:-1,Ch 1 dup inside a\nacestream://{a_dup}\n"
        "#EXTINF:-1,Non-Ace\nhttp://example.com/live.m3u8\n"
    )
    list_b.write_text(
        "#EXTM3U\n"
        f"#EXTINF:-1,Ch 1 from b (same infohash as a)\nacestream://{a_dup}\n"
        f"#EXTINF:-1,Ch 1 by bare infohash\nhttp://host:6878/ace/getstream?infohash={ih_shared}\n"
        f"#EXTINF:-1,Ch 2 unique to b\nacestream://{B}\n"
        f"#EXTINF:-1,Unresolved stays\nacestream://{C}\n"
    )
    monkeypatch.setattr(cfg.playlists, "sources", {"a": str(list_a), "b": str(list_b)})
    monkeypatch.setattr(cfg.playlists, "filter", False)
    monkeypatch.setattr(cfg.playlists, "deduplicate", False)
    monkeypatch.setattr(cfg.playlists, "deduplicate", True)
    monkeypatch.setattr(
        playlist,
        "live_index",
        lambda: pytest.fail("index not needed when filter=false"),
    )
    mapping = {A: ih_shared, a_dup: ih_shared, B: ih_only_b, C: None}
    monkeypatch.setattr(
        playlist.resolver, "resolve_all", lambda cids: {c: mapping[c] for c in cids}
    )
    playlist.resolver.keep_lists({})

    out_a = playlist.playlist("a")
    assert A in out_a and a_dup not in out_a and "http://example.com/live.m3u8" in out_a

    out_b = playlist.playlist("b")
    # ih_shared already appeared in list "a" (alphabetically before "b")
    assert a_dup not in out_b and ih_shared not in out_b
    assert B in out_b and C in out_b
    # list "a" still keeps ih_shared even after "b" ran (order is alphabetical, not fetch order)
    assert A in playlist.playlist("a")
    playlist.resolver.keep_lists({})


def test_index_playlist_filters_and_deduplicates_last(monkeypatch):
    import pytest

    ih_es = "1" * 40
    ih_dup = "2" * 40
    ih_ru = "3" * 40
    ih_low = "4" * 40
    monkeypatch.setattr(
        playlist,
        "live_index",
        lambda: {
            ih_es: {
                "infohash": ih_es,
                "name": "Sports One",
                "availability": 1.0,
                "bitrate": 800_000,
                "country": ["es"],
                "language": ["spa"],
                "categories": ["sport"],
            },
            ih_dup: {
                "infohash": ih_dup,
                "name": "Sports Two",
                "availability": 1.0,
                "country": ["es"],
                "language": ["spa"],
                "categories": ["sport"],
            },
            ih_ru: {
                "infohash": ih_ru,
                "name": "Match TV",
                "availability": 1.0,
                "bitrate": 600_000,
                "country": ["ru"],
                "language": ["rus"],
                "categories": ["sport"],
            },
            ih_low: {
                "infohash": ih_low,
                "name": "Low Avail ES",
                "availability": 0.75,
                "bitrate": 200_000,
                "country": ["es"],
                "language": ["spa"],
                "categories": ["movies"],
            },
        },
    )
    # Mark ih_dup as already present in a configured list ("z-list" sorts after "index",
    # yet the built-in index list must still deduplicate LAST)
    playlist.resolver.set_list("z-list", {}, {ih_dup})
    try:
        m3u = playlist.index_playlist(
            "http://127.0.0.1:6878/",
            {"country": ["es"], "min_availability": ["0.9"]},
            deduplicate=True,
        )
        assert m3u.startswith("#EXTM3U\n")
        assert f"http://127.0.0.1:6878/ace/getstream?infohash={ih_es}" in m3u
        assert 'group-title="sport",Sports One' in m3u
        assert ih_dup not in m3u  # deduplicated against z-list
        assert ih_ru not in m3u
        assert ih_low not in m3u

        # min_bitrate (in KB/s) and name substring
        m3u_br = playlist.index_playlist(
            "http://127.0.0.1:6878",
            {"min_bitrate": ["500"], "name": ["match"]},
        )
        assert ih_ru in m3u_br and ih_es not in m3u_br

        with pytest.raises(ValueError):
            playlist.index_playlist(
                "http://127.0.0.1:6878", {"min_availability": ["bad"]}
            )
    finally:
        playlist.resolver.keep_lists({})


def test_a_patterned_list_the_source_no_longer_has_stops_deduplicating(monkeypatch):
    import urllib.error

    from aceclient.config import cfg

    monkeypatch.setattr(cfg.playlists, "pattern", "http://127.0.0.1:10000/{name}.m3u")
    monkeypatch.setattr(cfg.playlists, "filter", False)
    monkeypatch.setattr(cfg.playlists, "deduplicate", True)
    monkeypatch.setattr(playlist, "patterned", set())
    monkeypatch.setattr(playlist.resolver, "lists", {})
    monkeypatch.setattr(playlist.resolver, "list_infohashes", {})
    monkeypatch.setattr(playlist.resolver, "in_lists", {})
    monkeypatch.setattr(playlist.resolver, "infohash_of", {A: "1" * 40}.get)
    one = f"#EXTM3U\n#EXTINF:-1,Same\nacestream://{A}\n"
    served = {"01-old": one, "02-new": one}

    def get(url, *a, **k):
        name = url.rsplit("/", 1)[1].removesuffix(".m3u")
        if name not in served:
            raise urllib.error.HTTPError(url, 404, "Not Found", None, None)
        return served[name].encode()

    monkeypatch.setattr(playlist, "http_get", get)
    playlist.playlist("01-old")
    assert A not in playlist.playlist("02-new")  # the earlier list has it
    del served["01-old"]  # renamed at the source
    with pytest.raises(urllib.error.HTTPError):
        playlist.playlist("01-old")
    assert "01-old" not in playlist.patterned
    assert A in playlist.playlist("02-new")
