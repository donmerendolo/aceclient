import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "prune_config", Path(__file__).parent.parent / "contrib" / "prune_config.py"
)
prune_config = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prune_config)


def test_a_removed_key_goes_with_its_comments_and_nothing_else():
    text = """[peers]
# established connections
max_peers = 20
# pieces ahead of the playhead we request
# (two lines of comment)
window = 16
# a key that stays
extra = []

[vpn]
# the gateway
gateway = "10.2.0.1"
# renew it this often
mapping_renew = 45.0
"""
    kept, gone = prune_config.prune(text.splitlines(keepends=True))
    assert [k for k, _ in gone] == ["peers.window", "vpn.mapping_renew"]
    assert (
        "".join(kept)
        == """[peers]
# established connections
max_peers = 20
# a key that stays
extra = []

[vpn]
# the gateway
gateway = "10.2.0.1"
"""
    )


def test_a_section_that_is_gone_goes_whole():
    text = """[trackers]
extra = []

[index]
# how long a copy is used
ttl = 300.0

[vpn]
source = ""
"""
    kept, gone = prune_config.prune(text.splitlines(keepends=True))
    assert [k for k, _ in gone] == ["index", "index.ttl"]
    assert (
        "".join(kept)
        == """[trackers]
extra = []

[vpn]
source = ""
"""
    )


def test_the_same_name_in_another_section_stays():
    kept, gone = prune_config.prune(["[stream]\n", "window = 3\n"])
    assert gone == [] and kept == ["[stream]\n", "window = 3\n"]


# no key is renamed now: these try the mechanism with one that could be
RENAMED = {"playlists.refresh_secs": "playlists.refresh_every"}


def test_a_renamed_key_gets_its_new_name_and_keeps_its_value(monkeypatch):
    monkeypatch.setattr(prune_config, "RENAMED", RENAMED)
    text = """[playlists]
# seconds between passes over the lists; refresh_secs is what it was called
keep_transports = true
refresh_secs = 1800.0
"""
    kept, gone = prune_config.prune(text.splitlines(keepends=True))
    assert gone == [("playlists.refresh_secs", "renamed to playlists.refresh_every")]
    assert "".join(kept) == text.replace("refresh_secs", "refresh_every")


def test_the_old_name_still_works_until_renamed(caplog, monkeypatch):
    from aceclient import config

    monkeypatch.setattr(config, "RENAMED", RENAMED)
    s = config.parse({"playlists": {"refresh_secs": 1800.0}})
    assert s.playlists.refresh_every == 1800.0
    assert "playlists.refresh_secs is now playlists.refresh_every" in caplog.text
    both = config.parse({"playlists": {"refresh_secs": 1.0, "refresh_every": 5.0}})
    assert both.playlists.refresh_every == 5.0  # the new name wins


def test_removed_key_does_not_eat_preceding_commented_keys_and_handles_commented_removed(
    monkeypatch,
):
    monkeypatch.setattr(prune_config, "RENAMED", RENAMED)
    text = """[peers]
# established connections
# max_peers = 20
# pieces ahead of the playhead we request
window = 16
# another removed key, commented out
# outlier = 30.0
# a key that stays
# extra = []

[playlists]
# old commented name
# refresh_secs = 600.0
"""
    kept, gone = prune_config.prune(text.splitlines(keepends=True))
    assert [k for k, _ in gone] == [
        "peers.window",
        "peers.outlier",
        "playlists.refresh_secs",
    ]
    assert (
        "".join(kept)
        == """[peers]
# established connections
# max_peers = 20
# a key that stays
# extra = []

[playlists]
# old commented name
# refresh_every = 600.0
"""
    )


def test_comment_defaults_comments_only_default_values():
    text = """[stream]
# cushion
start_behind = 30.0
dead_after = 45.0
skip_repeats = true

[playlists]
filter = false
deduplicate = false
"""
    kept, gone = prune_config.prune(
        text.splitlines(keepends=True), comment_defaults=True
    )
    assert [k for k, _ in gone] == [
        "stream.start_behind",
        "stream.skip_repeats",
        "playlists.filter",
    ]
    assert (
        "".join(kept)
        == """[stream]
# cushion
# start_behind = 30.0
dead_after = 45.0
# skip_repeats = true

[playlists]
# filter = false
deduplicate = false
"""
    )


def test_a_value_of_several_lines_is_taken_as_a_whole():
    text = """[trackers]
timeouts = [
  1,  # first
  2,
]
extra = [
]
interval = 3
"""
    for defaults in (False, True):
        kept, _ = prune_config.prune(text.splitlines(keepends=True), defaults)
        assert "".join(kept) == "[trackers]\nextra = [\n]\n"


def test_line_endings_are_kept_and_a_bom_is_no_obstacle(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    monkeypatch.setattr(prune_config.sys, "argv", ["prune_config.py", str(path)])
    for end in (b"\n", b"\r\n"):
        path.write_bytes(
            b"\xef\xbb\xbf"
            + end.join(
                [b"[peers]", b"window = 3", b"# lagging = 4", b"max_peers = 8", b""]
            )
        )
        prune_config.main()
        assert path.read_bytes() == end.join([b"[peers]", b"max_peers = 8", b""])
