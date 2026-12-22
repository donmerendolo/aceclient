import asyncio
import contextlib
import dataclasses
import math
import os
import re
import time
import tomllib
from pathlib import Path
from typing import get_origin, get_type_hints

import fake
import pytest
from hypothesis import given
from hypothesis import strategies as st

from aceclient import channel, cli, config, playlist, record, swarm
from aceclient.config import Settings, cfg, parse
from aceclient.peer import Peer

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
        {"stream": {"start_behind": 10**400}},
        {"stream": {"start_behind": 1e308}},
        {"vpn": {"source": "tun0"}},
        {"vpn": {"source": "10.2..0.2"}},
        {"peers": {"extra": ["1.2.3.4:0"]}},
        {"peers": {"extra": ["1.2.3.4:70000"]}},
        {"peers": {"extra": ["::1:8621"]}},
    ],
)
def test_out_of_range_settings_are_rejected(bad):
    with pytest.raises(ValueError):
        parse(bad)


@pytest.mark.skipif(os.name == "nt", reason="Windows parses it itself")
def test_a_player_with_a_quote_left_open_is_rejected():
    with pytest.raises(ValueError, match=r"stream\.player"):
        parse({"stream": {"player": "mpv --title='x -"}})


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


def test_a_trusted_proxy_that_is_not_an_ip_is_warned_of():
    proxies = ["10.0.0.2", "::1", "10.0.0.0/8", "nginx"]
    said = []
    config.parse({"server": {"trusted_proxies": proxies}}, said)
    assert len(said) == 2
    assert "'10.0.0.0/8' is ignored" in said[0] and "'nginx'" in said[1]


def test_entries_that_can_never_match_are_warned_of():
    record = ["all", "1A2B3c4d", "a" * 40, "acestream://" + "a" * 40, ""]
    trackers = ["udp://t.example:80", "https://t.example/announce", "t.example:80"]
    said = []
    config.parse({"log": {"record": record}, "trackers": {"extra": trackers}}, said)
    assert len(said) == 3
    assert "acestream://" in said[0] and "''" in said[1] and "'t.example:80'" in said[2]


def test_a_home_directory_in_a_path_is_expanded():
    home = os.path.expanduser("~")
    s = parse(
        {
            "log": {"record_dir": "~/r"},
            "collect": {"db": "~/c"},
            "playlists": {
                "cache_file": "~/i",
                "sources": {"a": "~/a.m3u", "b": "http://h/~b"},
            },
        }
    )
    paths = [s.log.record_dir, s.collect.db, s.playlists.cache_file]
    assert paths == [home + "/r", home + "/c", home + "/i"]
    assert s.playlists.sources == {"a": home + "/a.m3u", "b": "http://h/~b"}


def test_a_file_saved_with_a_bom_is_read(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("[peers]\nmax_peers = 8\n", encoding="utf-8-sig")
    assert config.ConfigFile(str(path)).read().peers.max_peers == 8


def test_a_change_that_cannot_be_read_yet_is_tried_again(tmp_path, monkeypatch, caplog):
    path = tmp_path / "config.toml"
    path.write_text("[peers]\nmax_peers = 8\n", encoding="utf-8")
    monkeypatch.setattr(config, "cfg", parse({}))
    cf = config.ConfigFile(str(path))
    config.apply(cf.read(), started=False)
    tries = []

    def in_use(*args):
        tries.append(args)
        if len(tries) < 4:
            raise PermissionError("in use")
        return open(*args)

    monkeypatch.setattr(config, "open", in_use, raising=False)
    path.write_text("[peers]\nmax_peers = 12\n", encoding="utf-8")

    async def run():
        task = asyncio.create_task(cf.watch(every=0.01))
        for _ in range(1000):
            if config.cfg.peers.max_peers == 12:
                break
            await asyncio.sleep(0.01)
        task.cancel()

    asyncio.run(run())
    assert config.cfg.peers.max_peers == 12
    assert caplog.text.count("not reloaded") == 1


NUMBERS = st.one_of(
    st.sampled_from([0, -1, 1, 10**400, 1e308, 5e-324, -0.0, math.inf, math.nan]),
    st.integers(),
    st.floats(),
)
TEXTS = st.one_of(
    st.text(max_size=12),
    st.sampled_from(["", "all", "\0", "a'b", "[::1]:1", "x:²", "http://{name}"]),
)
ANY = st.recursive(
    NUMBERS | TEXTS | st.booleans(),
    lambda v: st.lists(v, max_size=3) | st.dictionaries(TEXTS, v, max_size=3),
    max_leaves=4,
)


def of_type(tp):
    """Mostly what a setting takes, however extreme; now and then, anything."""
    if get_origin(tp) is list:
        right = st.lists(TEXTS, max_size=3)
    elif get_origin(tp) is dict:
        right = st.dictionaries(TEXTS, TEXTS, max_size=3)
    else:
        right = {bool: st.booleans(), str: TEXTS}.get(tp, NUMBERS)
    return st.integers(0, 9).flatmap(lambda n: right if n else ANY)


def sections():
    """What a config file could hold: some settings of each section."""
    return st.fixed_dictionaries(
        {},
        optional={
            name: st.fixed_dictionaries(
                {},
                optional={k: of_type(t) for k, t in get_type_hints(type(sec)).items()},
            )
            for name, sec in vars(Settings()).items()
        },
    )


@given(sections(), ANY)
def test_fuzz_a_config_is_taken_or_refused(data, junk):
    for d in (data, {"stream": junk}, {"junk": junk}):
        with contextlib.suppress(ValueError):  # what is shown to the user
            parse(d)


@given(sections(), st.sampled_from([0.05, 1.0, 60.0]))
def test_fuzz_a_config_that_is_taken_can_be_used(data, secs):
    # one setting at a time too: with several, one is nearly always refused
    alone = [{s: {k: v}} for s, vals in data.items() for k, v in vals.items()]
    before = Settings(**{k: dataclasses.replace(v) for k, v in vars(cfg).items()})
    try:
        for d in [data, *alone]:
            try:
                new = parse(d)
            except ValueError:
                continue
            config.apply(new, started=False)
            cfg.collect.enabled = False  # nothing written to disk
            use(secs)
    finally:
        config.apply(before, started=False)


def use(secs):
    """What the modules work out of the settings, for a channel at this pace."""
    out = channel.Output(secs=lambda: secs)
    out.join(asyncio.Queue())
    out(bytes(188))
    channel.parse_peers(cfg.peers.extra)
    s = swarm.Swarm(fake.transport(), [], out)
    p = Peer(s, ("192.0.2.1", 1))
    p.send, p.writer, p.choked, p.have = (lambda *a: None), True, False, {1, 2, 3}
    s.connected[p.addr] = p
    s.pace.piece_secs = secs
    for _ in range(3):
        s.schedule()
        s.dead(time.monotonic())
        s.upload.keep(1, bytes(12), 1.0)
        s.upload.rechoke()
    s.status(time.monotonic())
    s.own_stats()
    asyncio.run(asyncio.wait_for(s.upload.throttle(0), 5))
    record.wanted("a" * 40)
    math.ceil(cfg.log.record_minutes * 60 / record.SEGMENT)  # as Recorder does
    playlist.source_of("name")
    if cfg.stream.player:
        cli.player_cmd(cfg.stream.player)
