import pytest

from aceclient import playlist
from aceclient.transport import UnknownContentId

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
def fresh_cache(monkeypatch):
    monkeypatch.setattr(playlist, "_infohashes", {})
    monkeypatch.setattr(playlist, "load_cache", lambda: None)
    monkeypatch.setattr(playlist, "save_cache", lambda: None)
    monkeypatch.setattr(playlist, "_resolver_down_until", 0.0)


def test_keeps_live_and_non_ace(monkeypatch):
    monkeypatch.setattr(playlist, "live_index", lambda: {LIVE_A: {}, LIVE_C: {}})
    monkeypatch.setattr(playlist, "infohash_of", {A: LIVE_A, B: "2" * 40}.get)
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

    monkeypatch.setattr(playlist, "resolve_content_id", down)
    assert playlist.infohash_of(A) is None
    assert playlist._infohashes == {}


def test_unknown_id_is_cached(monkeypatch):
    def unknown(cid):
        raise UnknownContentId(cid)

    monkeypatch.setattr(playlist, "resolve_content_id", unknown)
    assert playlist.infohash_of(A) is None
    assert playlist._infohashes[A][0] is None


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

    monkeypatch.setattr(playlist, "resolve_content_id", down)
    assert playlist.resolve_all([A, B, C]) == {A: None, B: None, C: None}
    playlist.infohash_of("d" * 40)
    assert "d" * 40 not in calls  # paused after the failure


def test_same_id_resolved_once_across_lists(monkeypatch):
    import threading

    calls, gate = [], threading.Event()

    def slow(cid):
        calls.append(cid)
        gate.wait(2)
        raise UnknownContentId(cid)

    monkeypatch.setattr(playlist, "resolve_content_id", slow)
    results = []
    threads = [
        threading.Thread(target=lambda: results.append(playlist.resolve_all([A])))
        for _ in range(5)
    ]
    for t in threads:
        t.start()
    gate.set()
    for t in threads:
        t.join()
    assert calls == [A]
    assert results == [{A: None}] * 5


@pytest.mark.parametrize(
    ("raw", "clean"),
    [
        ("NBA League Pass FHDp ** --> ELCANO", "NBA League Pass"),
        ("Real Madrid TV 1080p *", "Real Madrid TV"),
        (
            "\U0001f13b\U0001f130\U0001f13b\U0001f138\U0001f136\U0001f130 TV",
            "LALIGA TV",
        ),
        ("Dazn F1 (SOLO EVENTOS) - New Era III ...d19", "Dazn F1"),
        ("ES: DAZN FORMULA 1 FHD - New Loop ...af8", "DAZN FORMULA 1"),
        ("Extreme Sports ...082", "Extreme Sports"),
        ("LUZ —> New Era", "LUZ"),
        ("\U0001f1ea\U0001f1f8AXN Spain\U0001f1ea\U0001f1f8", "AXN Spain"),
        ("\U0001f6b4‍♂️ EUROSPORT 1\U0001f6b4‍♂️", "EUROSPORT 1"),
        ("\U0001f539Movistar La Liga HDR by @Imhotepl", "Movistar La Liga"),
        ("\U0001f539Canal 1 <1RFEF>", "Canal 1 1RFEF"),
        ("Eventual (Mundial)", "Eventual (Mundial)"),
    ],
)
def test_clean_name(raw, clean):
    assert playlist.clean_name(raw) == clean


def test_clean_names_in_extinf():
    m3u = (
        '#EXTM3U\n#EXTINF:-1 tvg-name="Gol TV 1080p **" group-title="A, B",'
        "Gol TV 1080p **\nacestream://x\n#EXTINF:-1,\U0001f539\nacestream://y\n"
    )
    assert playlist.clean_names(m3u) == (
        '#EXTM3U\n#EXTINF:-1 tvg-name="Gol TV" group-title="A, B",Gol TV\n'
        "acestream://x\n#EXTINF:-1,\U0001f539\nacestream://y\n"
    )
