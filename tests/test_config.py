import dataclasses
import os
import re
import tomllib
from pathlib import Path

import pytest

from aceclient import config
from aceclient.config import Settings, parse

EXAMPLES = ["config.example.toml", "config.example.en.toml"]  # Spanish, English
COMMENTED_KEY = re.compile(r"^#\s*([a-z][a-z0-9_]*\s*=\s*.+)$")


def example(name, uncomment=True):
    raw = (Path(__file__).parent.parent / name).read_text("utf-8")
    if not uncomment:
        return tomllib.loads(raw)
    out, section = [], ""
    for line in raw.splitlines():
        s = line.strip()
        if s.startswith("[") and s.endswith("]"):
            section = s[1:-1]
        elif section != "playlists.sources" and (m := COMMENTED_KEY.match(line)):
            try:
                tomllib.loads(m[1])
                line = m[1]
            except tomllib.TOMLDecodeError:
                pass
        out.append(line)
    return tomllib.loads("\n".join(out))


def keys(table):
    """ "section.key" of every setting in a parsed config, in the file's order."""
    return [f"{section}.{key}" for section, t in table.items() for key in t]


@pytest.mark.parametrize("name", EXAMPLES)
def test_example_config_is_every_default(name):
    # copied as-is, every key stays commented out so users inherit future defaults
    raw = example(name, uncomment=False)
    assert keys(raw) == ["playlists.sources"]
    assert parse(raw) == Settings()
    # uncommented, every default in Settings appears once with its exact default
    every = [
        f"{s.name}.{k.name}"
        for s in dataclasses.fields(Settings)
        for k in dataclasses.fields(getattr(Settings(), s.name))
    ]
    uncommented = example(name, uncomment=True)
    assert sorted(keys(uncommented)) == sorted(every)
    assert parse(uncommented) == Settings()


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


def test_default_state_and_config_paths_by_platform(monkeypatch, tmp_path):
    # Explicit STATE_DIRECTORY wins; empty string disables disk state
    monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
    assert config.default_state_dir() == str(tmp_path)
    assert config.state_path("peers.json") == str(tmp_path / "peers.json")
    monkeypatch.setenv("STATE_DIRECTORY", "")
    assert config.default_state_dir() is None
    assert config.state_path("peers.json") is None

    # Without STATE_DIRECTORY, falls back to per-user OS directories
    monkeypatch.delenv("STATE_DIRECTORY")
    monkeypatch.setattr(config.os, "name", "nt")
    monkeypatch.setenv("LOCALAPPDATA", r"C:\Users\u\AppData\Local")
    monkeypatch.setenv("APPDATA", r"C:\Users\u\AppData\Roaming")
    assert config.default_state_dir().endswith("aceclient")
    assert "Local" in config.default_state_dir()
    assert config.default_config_path().endswith("config.toml")
    assert "Roaming" in config.default_config_path()

    monkeypatch.setattr(config.os, "name", "posix")
    monkeypatch.setattr(config.sys, "platform", "darwin")
    assert "Application Support" in config.default_state_dir()
    assert "Application Support" in config.default_config_path()

    monkeypatch.setattr(config.sys, "platform", "linux")
    monkeypatch.setenv("XDG_STATE_HOME", "/tmp/state")
    monkeypatch.setenv("XDG_CONFIG_HOME", "/tmp/cfg")
    assert config.default_state_dir().replace("\\", "/") == "/tmp/state/aceclient"
    assert (
        config.default_config_path().replace("\\", "/")
        == "/tmp/cfg/aceclient/config.toml"
    )


def test_configuration_directory_comes_before_the_per_user_config(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "user"))
    monkeypatch.setattr(config.os, "name", "posix")
    monkeypatch.setattr(config.sys, "platform", "linux")
    user = str(tmp_path / "user" / "aceclient" / "config.toml")
    assert config.config_candidates() == [user]
    # systemd joins several directories with os.pathsep: the first one counts
    etc = tmp_path / "etc"
    monkeypatch.setenv("CONFIGURATION_DIRECTORY", str(etc) + os.pathsep + "/other")
    assert config.config_candidates() == [str(etc / "config.toml"), user]
    monkeypatch.setenv("CONFIGURATION_DIRECTORY", "")
    assert config.config_candidates() == [user]


def test_config_warnings_track_removed_keys_and_reload_errors(monkeypatch, tmp_path):
    import asyncio

    path = tmp_path / "config.toml"
    path.write_text("[peers]\nwindow = 16\nmax_peers = 8\n", encoding="utf-8")
    monkeypatch.setattr(config, "cfg", parse({}))
    cf = config.ConfigFile(str(path))
    s = cf.read()
    config.apply(s, started=False, notices=cf.notices)
    assert any("peers.window is no longer used" in w for w in config.status_warnings())

    # Broken hot-reload records reload_error while keeping old values
    path.write_text("[peers]\nmax_peers = -5\n", encoding="utf-8")

    async def watch_until(done):
        task = asyncio.create_task(cf.watch(every=0.01))
        for _ in range(1000):  # as long as a busy machine needs
            if done():
                break
            await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(watch_until(lambda: config.reload_error))
    assert config.cfg.peers.max_peers == 8
    assert any("not reloaded" in w for w in config.status_warnings())

    # Fixing the file clears both the reload error and removed-key warnings
    path.write_text("[peers]\nmax_peers = 12\n", encoding="utf-8")
    asyncio.run(watch_until(lambda: config.cfg.peers.max_peers == 12))
    assert config.status_warnings() == []


def test_an_upload_keep_below_start_behind_is_warned_of_only_if_set():
    def notices(**sections):
        config.parse(sections, said := [])
        return said

    assert "upload.keep = 10" in notices(upload={"keep": 10})[0]
    assert notices(stream={"start_behind": 60}) == []  # not of the user's choosing
    assert notices(upload={"keep": 0}) == notices(upload={"keep": 45}) == []
