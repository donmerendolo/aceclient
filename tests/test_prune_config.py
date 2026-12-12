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
