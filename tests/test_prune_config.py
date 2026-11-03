import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "prune_config", Path(__file__).parent.parent / "contrib" / "prune_config.py"
)
prune_config = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prune_config)


def test_a_removed_key_goes_with_its_comments_and_nothing_else():
    text = """[peers]
# speed window
rate_window = 5.0
# pieces ahead of the playhead we request
# (two lines of comment)
window = 16
# a key that stays
backlog = 2.0

[vpn]
# a forwarded port's lifetime
mapping_lifetime = 60
# renew it this often
mapping_renew = 45.0
"""
    kept, gone = prune_config.prune(text.splitlines(keepends=True))
    assert [k for k, _ in gone] == ["peers.window", "vpn.mapping_renew"]
    assert (
        "".join(kept)
        == """[peers]
# speed window
rate_window = 5.0
# a key that stays
backlog = 2.0

[vpn]
# a forwarded port's lifetime
mapping_lifetime = 60
"""
    )


def test_the_same_name_in_another_section_stays():
    kept, gone = prune_config.prune(["[stream]\n", "window = 3\n"])
    assert gone == [] and kept == ["[stream]\n", "window = 3\n"]


def test_a_renamed_key_gets_its_new_name_and_keeps_its_value():
    text = """[playlists]
# seconds between those requests; doubled after each failure, up to
# transport_max_wait, unless a server asks for a wait with Retry-After
transport_every = 2.0
transport_max_wait = 1800.0
"""
    kept, gone = prune_config.prune(text.splitlines(keepends=True))
    assert gone == [
        ("playlists.transport_max_wait", "renamed to playlists.outage_max_wait")
    ]
    assert "".join(kept) == text.replace("transport_max_wait", "outage_max_wait")


def test_the_old_name_still_works_until_renamed(caplog):
    from aceclient.config import parse

    s = parse({"playlists": {"transport_max_wait": 1800.0}})
    assert s.playlists.outage_max_wait == 1800.0
    assert (
        "playlists.transport_max_wait is now playlists.outage_max_wait" in caplog.text
    )
    both = parse({"playlists": {"transport_max_wait": 1.0, "outage_max_wait": 5.0}})
    assert both.playlists.outage_max_wait == 5.0  # the new name wins
