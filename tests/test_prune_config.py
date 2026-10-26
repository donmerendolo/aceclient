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
