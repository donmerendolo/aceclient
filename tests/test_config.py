import tomllib
from pathlib import Path

import pytest

from aceclient.config import Settings, parse


@pytest.mark.parametrize("name", ["config.example.toml", "config.example.en.toml"])
def test_example_config_is_the_defaults(name):
    # one with its comments in Spanish, one in English: both list every default
    example = Path(__file__).parent.parent / name
    assert parse(tomllib.loads(example.read_text(encoding="utf-8"))) == Settings()


def test_removed_keys_are_ignored_with_a_warning(caplog):
    s = parse({"peers": {"window": 16, "max_peers": 7}, "vpn": {"mapping_renew": 45.0}})
    assert s.peers.max_peers == 7
    assert "peers.window is no longer used" in caplog.text
    assert "vpn.mapping_renew is no longer used" in caplog.text


def test_unknown_keys_are_still_errors():

    with pytest.raises(ValueError, match=r"unknown key peers\.windw"):
        parse({"peers": {"windw": 16}})


def test_a_string_for_a_list_is_a_clear_error():

    with pytest.raises(ValueError, match=r"log\.record: expected list"):
        parse({"log": {"record": "all"}})
