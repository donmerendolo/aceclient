import dataclasses
import tomllib
from pathlib import Path

import pytest

from aceclient import config
from aceclient.config import Settings, parse

EXAMPLES = ["config.example.toml", "config.example.en.toml"]  # Spanish, English


def example(name):
    return tomllib.loads((Path(__file__).parent.parent / name).read_text("utf-8"))


def keys(table):
    """ "section.key" of every setting in a parsed config, in the file's order."""
    return [f"{section}.{key}" for section, t in table.items() for key in t]


@pytest.mark.parametrize("name", EXAMPLES)
def test_example_config_is_every_default(name):
    # a missing key would just be its default: each must be there, once
    every = [
        f"{s.name}.{k.name}"
        for s in dataclasses.fields(Settings)
        for k in dataclasses.fields(getattr(Settings(), s.name))
    ]
    assert sorted(keys(example(name))) == sorted(every)
    assert parse(example(name)) == Settings()


def test_example_configs_go_in_the_same_order():
    # so the two can be read side by side, comment against comment
    assert keys(example(EXAMPLES[0])) == keys(example(EXAMPLES[1]))


def test_removed_keys_are_ignored_with_a_warning(caplog):
    s = parse({"peers": {"window": 16, "max_peers": 7}, "vpn": {"mapping_renew": 45.0}})
    assert s.peers.max_peers == 7
    assert "peers.window is no longer used" in caplog.text
    assert "vpn.mapping_renew is no longer used" in caplog.text


def test_a_section_that_is_gone_still_loads(caplog):
    # [index] only held removed settings; old files and pruned ones (an empty
    # header left) must load, and anything else in it is still an error
    assert parse({"index": {"ttl": 60.0}}) == parse({"index": {}}) == Settings()
    assert "index.ttl is no longer used" in caplog.text
    with pytest.raises(ValueError, match=r"unknown key index\.tll"):
        parse({"index": {"tll": 60.0}})


def test_unknown_keys_are_still_errors():

    with pytest.raises(ValueError, match=r"unknown key peers\.windw"):
        parse({"peers": {"windw": 16}})


def test_a_string_for_a_list_is_a_clear_error():

    with pytest.raises(ValueError, match=r"log\.record: expected list"):
        parse({"log": {"record": "all"}})


def test_a_change_applied_while_running_is_told_to_the_listeners(monkeypatch):
    told = []
    monkeypatch.setattr(config, "listeners", [told.append])
    before = parse({})
    monkeypatch.setattr(config, "cfg", before)
    config.apply(parse({"stream": {"start_behind": 12.0}}), started=True)
    assert told == [{"stream.start_behind": (30.0, 12.0)}]
    config.apply(parse({"stream": {"start_behind": 12.0}}), started=True)
    assert len(told) == 1  # nothing changed: nothing told


@pytest.mark.parametrize(
    "bad",
    [
        {"server": {"port": -1}},
        {"server": {"port": 70000}},
        {"server": {"idle_close": -1.0}},
        {"stream": {"start_behind": -1.0}},
        {"stream": {"dead_after": 0.0}},
        {"peers": {"max_peers": 0}},
        {"upload": {"keep": -1.0}},
        {"log": {"record_minutes": 0.0}},
        {"stream": {"start_behind": float("nan")}},
        {"stream": {"dead_after": float("inf")}},
        {"peers": {"extra": ["1.2.3.4:0"]}},
        {"peers": {"extra": ["1.2.3.4:70000"]}},
        {"peers": {"extra": ["::1:8621"]}},
    ],
)
def test_out_of_range_settings_are_rejected(bad):
    with pytest.raises(ValueError):
        parse(bad)


def test_ipv6_extra_peer_and_active_recording_debug_level(monkeypatch):
    import logging

    s = parse({"peers": {"extra": ["[::1]:8621"]}})
    assert s.peers.extra == ["[::1]:8621"]
    monkeypatch.setattr(config, "debug_needed", [lambda: True])
    monkeypatch.setattr(config, "cfg", parse({}))
    config.apply(parse({"log": {"level": "warning", "record": []}}), started=False)
    assert logging.getLogger().level == logging.DEBUG
