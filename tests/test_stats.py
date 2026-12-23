import asyncio
import datetime
import json
import math
import threading
import time

import fake
import pytest

from aceclient import collect, stats
from aceclient.bencode import bdecode
from aceclient.config import cfg
from aceclient.listen import swarms
from aceclient.swarm import ChannelDead, Swarm
from aceclient.writer import state

IH = "ab" * 20
DAY = 86400.0
NOON = datetime.datetime(2026, 3, 10, 12, tzinfo=datetime.UTC).timestamp()


@pytest.fixture
def disk(monkeypatch, tmp_path):
    monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
    return tmp_path / "stats.json"


def restart(monkeypatch):
    state.join()
    monkeypatch.setattr(stats, "_store", None)


def test_kept_across_restarts(monkeypatch, disk):
    s = stats.open_channel(IH, "Test channel")
    s.sync(1000, 500, 60.0, 1, 4.5, 2, 1, 12.5)
    stats.note_upload_rate(3000)
    stats.save()
    before, chan = stats.totals(), stats.channel(IH)
    assert before["got"] == 1000 and before["sent"] == 500 and before["secs"] == 60
    assert before["top_up_rate"] == 3000 and before["opens"] == 1
    assert before["stalls"] == 1 and before["stall_secs"] == 4.5
    assert before["repeats"] == 2 and before["remux_repeats"] == 1
    assert before["repeat_secs"] == 12.5
    restart(monkeypatch)
    assert stats.totals() == before and stats.channel(IH) == chan
    s = stats.open_channel(IH)  # a new session adds up; no name keeps the old one
    s.sync(10, 5, 1.0, 0, 0.0, 0, 0, 0.0, save=True)
    restart(monkeypatch)
    stats.open_channel("cd" * 20)
    assert stats.totals()["opens"] == 3  # of all channels
    chan = stats.channel(IH)
    assert chan.pop("last_seen") > 0
    assert chan == {
        "name": "Test channel",
        "got": 1010,
        "sent": 505,
        "opens": 2,
        "secs": 61.0,
        "stalls": 1,
        "stall_secs": 4.5,
        "repeats": 2,
        "remux_repeats": 1,
        "repeat_secs": 12.5,
    }


def test_saved_only_when_there_is_something_new(monkeypatch, disk):
    kept = []
    monkeypatch.setattr(stats, "keep", lambda *a: kept.append(a) or True)
    stats.save()
    assert not kept
    stats.open_channel(IH)
    stats.save()
    stats.save()
    assert len(kept) == 1


def test_open_channels_share_a_save_every_so_often(monkeypatch, disk):
    kept, clock = [], [1000.0]
    monkeypatch.setattr(stats, "keep", lambda *a: kept.append(a) or True)
    monkeypatch.setattr(stats.time, "monotonic", lambda: clock[0])
    a, b = stats.open_channel(IH), stats.open_channel("cd" * 20)
    for s in (a, b):
        s.sync(1, 0, 0, 0, 0, 0, 0, 0, save=True, force=False)
    assert len(kept) == 1
    clock[0] += stats.SAVE_EVERY - 1
    stats.save(force=False)
    assert len(kept) == 1
    clock[0] += 1
    stats.save(force=False)
    assert len(kept) == 2  # what b added wasn't forgotten
    a.sync(2, 0, 0, 0, 0, 0, 0, 0, save=True)  # closing: now
    assert len(kept) == 3


def test_a_save_left_out_is_made_later(monkeypatch, disk):
    stats.open_channel(IH)
    with monkeypatch.context() as m:
        m.setattr(stats, "keep", lambda *a: False)  # too many waiting
        stats.save()
    stats.save(force=False)
    state.join()
    assert json.loads(disk.read_text())["opens"] == 1


def test_json_is_made_in_the_thread_from_a_copy(monkeypatch, disk):
    threads, dumps, go = [], json.dumps, threading.Event()

    def spy(data):
        threads.append(threading.current_thread().name)
        return dumps(data)

    monkeypatch.setattr(stats.json, "dumps", spy)
    stats.note_upload_rate(10)
    s = stats.open_channel(IH)
    state.put(go.wait)
    try:
        stats.save()
        s.sync(5, 0, 0, 0, 0, 0, 0, 0)  # before it is written: for the next one
        stats.note_upload_rate(20)
    finally:
        go.set()
    state.join()
    assert threads == ["state"]
    data = json.loads(disk.read_text())
    assert data["got"] == data["channels"][IH]["got"] == 0
    assert list(data["top_up_days"].values()) == [10]


def test_only_what_grew_is_added():
    s = stats.open_channel(IH)
    for got in (100, 100, 50, 100, 130):  # the dip and the way back add nothing
        s.sync(got, 0, 5.0, 1, 2.0, 0, 0, 0.0)
    assert stats.totals()["got"] == stats.channel(IH)["got"] == 130
    assert stats.totals()["secs"] == stats.channel(IH)["secs"] == 5.0
    assert stats.channel(IH)["stalls"] == 1


def test_every_channel_is_given_out_as_a_copy():
    assert stats.channels() == []
    stats.open_channel(IH, "One")
    stats.open_channel("cd" * 20, "Two")
    one, two = stats.channels()
    assert (one["infohash"], one["name"], one["opens"]) == (IH, "One", 1)
    assert two == {"infohash": "cd" * 20, **stats.channel("cd" * 20)}
    one["got"] = 5
    assert stats.channel(IH)["got"] == 0 and "infohash" not in stats.channel(IH)


def test_copies_are_given_out():
    stats.open_channel(IH)
    stats.channel(IH)["got"] = 99
    assert stats.channel(IH)["got"] == 0
    assert stats.channel("cd" * 20) is None


@pytest.mark.parametrize(
    "text", ["", "{", "[]", "null", "\xff", "[" * 200_000, '{"got": ' + "9" * 5000]
)
def test_a_broken_file_is_said_and_left_as_it_is(disk, caplog, text):
    disk.write_text(text, encoding="latin-1")
    assert stats.totals()["got"] == 0 and stats.totals()["since"] > 0
    assert "ignoring" in caplog.text and "stats.json" in caplog.text
    before = disk.read_bytes()
    s = stats.open_channel(IH)
    s.sync(100, 0, 0, 0, 0, 0, 0, 0, save=True)
    stats.save()
    state.join()
    assert disk.read_bytes() == before
    assert stats.totals()["got"] == 100  # counted in memory all the same


def test_a_file_that_cannot_be_opened_is_not_written_over(monkeypatch, disk, caplog):
    disk.mkdir()  # an OSError on every system
    kept = []
    monkeypatch.setattr(stats, "keep", lambda *a: kept.append(a) or True)
    stats.open_channel(IH)
    stats.save()
    assert "not overwriting" in caplog.text and not kept


def test_no_file_is_no_warning(disk, caplog):
    assert stats.totals()["got"] == 0 and not caplog.text


@pytest.mark.parametrize(
    "bad", [True, "7", None, [], {}, -1, math.nan, math.inf, 10**400]
)
def test_values_that_make_no_sense_are_left_out(disk, bad):
    today = datetime.datetime.now(datetime.UTC).date().isoformat()
    disk.write_text(
        json.dumps(
            {
                "since": bad,
                "got": bad,
                "sent": 7,
                "secs": bad,
                "top_up_days": {today: bad},
                "channels": {
                    IH: {"name": bad if bad != "7" else 7, "got": bad, "opens": 3},
                    "AB" * 20: {},  # not as we write them
                    "short": {},
                    "cd" * 20: bad or 1,
                },
            }
        )
    )
    t = stats.totals()
    assert t["since"] > 1e9 and t["got"] == t["secs"] == t["top_up_rate"] == 0
    assert t["sent"] == 7
    assert list(stats.load().channels) == [IH]
    c = stats.channel(IH)
    assert c["name"] == "" and c["got"] == 0 and c["opens"] == 3


@pytest.mark.parametrize("bad", [[], 1, "x", None])
def test_containers_of_another_type_are_left_out(disk, bad):
    disk.write_text(json.dumps({"got": 5, "top_up_days": bad, "channels": bad}))
    assert stats.totals()["got"] == 5 and not stats.load().channels


def test_days_read_from_the_file_are_checked(disk):
    today = datetime.datetime.now(datetime.UTC).date()
    ago = lambda n: (today - datetime.timedelta(days=n)).isoformat()
    days = {
        ago(8): 9000,
        ago(2): 100,
        ago(-5): 9000,  # written with the clock wrong
        today.strftime("%Y%m%d"): 9000,
        "2026-13-40": 9000,
        "x": 9000,
    }
    disk.write_text(json.dumps({"top_up_days": days}))
    assert stats.load().top_up_days == {ago(2): 100}


def test_the_top_rate_goes_down_as_days_go_by():
    stats.note_upload_rate(0, now=NOON)
    assert stats.top_up_rate(NOON) == 0
    stats.note_upload_rate(5000.9, now=NOON)
    stats.note_upload_rate(4000, now=NOON + 60)  # not the day's top
    stats.note_upload_rate(2000, now=NOON + 3 * DAY)
    assert stats.load().top_up_days == {"2026-03-10": 5000, "2026-03-13": 2000}
    assert stats.top_up_rate(NOON + 6 * DAY) == 5000
    midnight = NOON + 6.5 * DAY
    assert stats.top_up_rate(midnight - 1) == 5000
    assert stats.top_up_rate(midnight) == 2000
    assert stats.top_up_rate(NOON + 10 * DAY) == 0


def test_the_channel_longest_unused_goes_first(monkeypatch, disk):
    monkeypatch.setattr(stats, "MAX_CHANNELS", 2)
    a, b, c = ("a" * 40, "b" * 40, "c" * 40)
    first = stats.open_channel(a)
    stats.open_channel(b)
    first.sync(1, 0, 0, 0, 0, 0, 0, 0)  # used again
    stats.open_channel(c)
    assert list(stats.load().channels) == [a, c]
    stats.save()
    restart(monkeypatch)
    assert list(stats.load().channels) == [a, c]  # the order is kept too
    restart(monkeypatch)
    monkeypatch.setattr(stats, "MAX_CHANNELS", 1)
    assert list(stats.load().channels) == [c]


def test_the_totals_keep_what_a_forgotten_channel_added(monkeypatch, disk):
    monkeypatch.setattr(stats, "MAX_CHANNELS", 1)
    stats.open_channel(IH).sync(10, 20, 30.0, 1, 1.5, 2, 3, 2.5)
    stats.open_channel("cd" * 20).sync(1, 2, 3.0, 1, 0.5, 1, 1, 0.5)
    assert stats.channel(IH) is None
    stats.save()
    restart(monkeypatch)
    t = stats.totals()
    assert {k: t[k] for k in (*stats.SYNCED, "opens")} == {
        "got": 11,
        "sent": 22,
        "secs": 33.0,
        "stalls": 2,
        "stall_secs": 2.0,
        "repeats": 3,
        "remux_repeats": 4,
        "repeat_secs": 3.0,
        "opens": 2,
    }


def test_a_long_name_is_cut():
    stats.open_channel(IH, "x" * 10_000)
    assert len(stats.channel(IH)["name"]) == stats.MAX_NAME
    stats.note_rates([(IH, "x" * 10_000, 1)], [])
    assert len(stats.totals()["peak_up"]["channels"][0]["name"]) == stats.MAX_NAME


def test_the_all_time_peaks(monkeypatch, disk):
    other = "cd" * 20
    stats.note_rates([(IH, "A", 0)], [], now=NOON)
    assert stats.totals()["peak_up"] is stats.totals()["peak_down"] is None
    assert not stats.load().dirty
    stats.note_rates([(IH, "A", 100)], [(IH, "A", 700.9)], now=NOON)
    alone = {
        "rate": 700,
        "at": NOON,
        "channels": [{"infohash": IH, "name": "A", "rate": 700}],
    }
    assert stats.totals()["peak_down"] == alone
    up = [(IH, "A", 100), (other, "B", 300), ("ef" * 20, "C", 0)]
    stats.note_rates(up, [(IH, "A", 700)], now=NOON + 1)  # as much is no new peak
    assert stats.top_up_rate(NOON) == 400
    together = {
        "rate": 400,
        "at": NOON + 1,
        "channels": [
            {"infohash": other, "name": "B", "rate": 300},
            {"infohash": IH, "name": "A", "rate": 100},
        ],
    }
    assert stats.totals()["peak_up"] == together
    assert stats.totals()["peak_down"] == alone
    stats.save()
    restart(monkeypatch)
    assert stats.totals()["peak_up"] == together
    assert stats.totals()["peak_down"] == alone
    assert stats.top_up_rate(NOON + 30 * DAY) == 0  # the week's is another matter
    stats.note_rates([(IH, "A", 399)], [], now=NOON + 30 * DAY)
    assert stats.totals()["peak_up"] == together
    for mine in (stats.totals(), stats.load().snapshot()):  # copies, all the way in
        mine["peak_up"]["channels"][0]["rate"] = mine["peak_down"]["rate"] = 1
        mine["peak_down"]["channels"].clear()
    assert stats.totals()["peak_up"] == together
    assert stats.totals()["peak_down"] == alone


def test_a_peak_keeps_only_the_fastest_channels(disk):
    n = stats.MAX_PEAK_CHANNELS + 5
    stats.note_rates([(f"{i:040x}", "", i) for i in range(1, n + 1)], [])
    peak = stats.totals()["peak_up"]
    assert peak["rate"] == n * (n + 1) // 2  # of all of them
    fastest = list(range(n, 5, -1))
    assert [c["rate"] for c in peak["channels"]] == fastest
    channels = [{"infohash": f"{i:040x}", "rate": i} for i in range(1, n + 1)]
    peak = stats.Store({"peak_up": peak | {"channels": channels}}).peak_up
    assert [c["rate"] for c in peak["channels"]] == fastest


GOOD = {"infohash": IH, "name": "A", "rate": 5}


@pytest.mark.parametrize(
    "bad",
    [
        *([], 1, "x", None, {}),
        *({"rate": r} for r in (0, -1, 0.5, True, "5", None, math.nan, 10**400)),
        *({"at": at} for at in (0, -1, True, "5", None, math.inf)),
        *({"channels": c} for c in (None, {}, "x", 5, [], [None, 1, "x", [], {}])),
        *(
            {"channels": [GOOD | {"infohash": ih}]}
            for ih in (None, 5, [], "", "AB" * 20, IH + "0", IH + "\n")
        ),
        *({"channels": [GOOD | {"rate": r}]} for r in (0, -1, "5", True, math.nan)),
    ],
)
def test_a_peak_that_makes_no_sense_is_left_out(disk, bad):
    if isinstance(bad, dict) and bad:
        bad = {"rate": 5, "at": NOON, "channels": [GOOD]} | bad
    disk.write_text(json.dumps({"got": 5, "peak_up": bad, "peak_down": bad}))
    t = stats.totals()
    assert t["peak_up"] is t["peak_down"] is None and t["got"] == 5


def test_a_peak_read_from_the_file_is_made_clean(disk):
    channels = [
        {"infohash": "cd" * 20, "name": 7, "rate": 2, "more": 1},
        None,
        GOOD | {"name": "x" * 10_000},
    ]
    peak = {"rate": 7, "at": NOON, "channels": channels, "more": [1]}
    disk.write_text(json.dumps({"peak_down": peak}))
    assert stats.totals()["peak_down"] == {
        "rate": 7,
        "at": NOON,
        "channels": [
            {"infohash": IH, "name": "x" * stats.MAX_NAME, "rate": 5},
            {"infohash": "cd" * 20, "name": "", "rate": 2},
        ],
    }


def test_a_swarm_adds_what_it_did():
    s = Swarm(fake.transport(), [], None)
    s.pieces.received, s.upload.uploaded = 100, 50
    s.sync_stats(s.opened_at + 10)
    s.sync_stats(s.opened_at + 10)
    c = stats.channel(s.t.infohash.hex())
    assert (c["name"], c["opens"], c["got"], c["sent"]) == ("Test channel", 1, 100, 50)
    assert c["secs"] == pytest.approx(10)
    assert c["last_seen"] > 1e9  # the time of day, not the monotonic clock


def uploading(bps, number=0):
    """A swarm that has been uploading at that rate."""
    s = Swarm(fake.transport(infohash=bytes([number]) * 20), [], None)
    s.upload.rates.extend([(0.0, 0), (1.0, bps)])
    s.rates.extend([(0.0, 0), (1.0, 2 * bps)])
    assert s.upload.rate() == bps
    return s


def test_the_top_rate_is_of_all_open_channels_together(monkeypatch):
    monkeypatch.setattr(cfg.upload, "enabled", True)
    a, b = uploading(3000, 1), uploading(4000, 2)
    token = collect.probing.set(True)
    try:
        probe = uploading(50_000, 3)
    finally:
        collect.probing.reset(token)
    a.note_rates()  # not in swarms yet: at least its own
    assert stats.top_up_rate() == 3000
    for s in (a, b, probe):
        monkeypatch.setitem(swarms, s.t.infohash, s)
    probe.note_rates()
    assert stats.top_up_rate() == 3000
    monkeypatch.setattr(cfg.upload, "enabled", False)
    a.note_rates()
    assert stats.top_up_rate() == 3000
    monkeypatch.setattr(cfg.upload, "enabled", True)
    a.note_rates()
    assert stats.top_up_rate() == 7000
    t = stats.totals()
    for peak, x in ((t["peak_up"], 1), (t["peak_down"], 2)):  # the probe isn't there
        assert peak["rate"] == 7000 * x
        assert peak["channels"] == [
            {"infohash": "02" * 20, "name": "Test channel", "rate": 4000 * x},
            {"infohash": "01" * 20, "name": "Test channel", "rate": 3000 * x},
        ]


def test_the_download_peak_is_noted_with_the_upload_off(monkeypatch):
    monkeypatch.setattr(cfg.upload, "enabled", False)
    uploading(3000).note_rates()
    assert stats.totals()["peak_down"]["rate"] == 6000
    assert stats.totals()["peak_up"] is None and stats.top_up_rate() == 0


def test_a_channel_open_for_days_does_not_renew_an_old_top_rate(monkeypatch):
    monkeypatch.setattr(cfg.upload, "enabled", True)
    monkeypatch.setattr(cfg.upload, "max_rate", 0)
    clock = [NOON]
    monkeypatch.setattr(stats.time, "time", lambda: clock[0])
    s = uploading(9000)
    s.upload.top_rate = 9000
    s.note_rates()
    s.upload.rates.clear()
    s.upload.rates.extend([(0.0, 0), (1.0, 2000)])
    for day in range(1, 10):
        clock[0] = NOON + day * DAY
        s.note_rates()
        s.sync_stats()
        mi = bdecode(s.myinfo())
        assert mi[b"d"] == (9000 if day < 7 else 2000)
        assert mi[b"e"] == 9000


def test_the_loop_notes_the_upload_rate_and_saves_now_and_then(monkeypatch):
    monkeypatch.setattr(cfg.upload, "enabled", True)
    s = Swarm(fake.transport(), [], None)
    now = time.monotonic()
    s.upload.rates.append((now - 1, 0))
    s.upload.uploaded = 5000
    s.rates.append((now - 1, 0))
    s.pieces.received = 8000
    s.stats_at = now - 1000
    synced = []
    monkeypatch.setattr(s, "sync_stats", lambda *a, **kw: synced.append(kw))
    monkeypatch.setattr(s.peers, "spawn", lambda coro: coro.close())
    monkeypatch.setattr(s.peers, "dial", lambda now: None)
    monkeypatch.setattr(s, "dead", lambda now: "over")
    with pytest.raises(ChannelDead):
        asyncio.run(s.loop())
    assert stats.top_up_rate() == pytest.approx(5000, rel=0.5)
    assert stats.totals()["peak_up"]["rate"] == stats.top_up_rate()
    assert stats.totals()["peak_down"]["rate"] == pytest.approx(8000, rel=0.5)
    assert synced == [{"save": True, "force": False}]


def test_a_swarm_saves_on_closing(monkeypatch, disk):
    async def go():
        s = Swarm(fake.transport(), [], None)
        s.pieces.received = 100

        async def loop():
            raise RuntimeError

        s.loop = loop
        with pytest.raises(RuntimeError):
            await s.run()

    asyncio.run(go())
    restart(monkeypatch)
    assert stats.totals()["got"] == 100


def test_a_probe_leaves_no_trace():
    token = collect.probing.set(True)
    try:
        s = Swarm(fake.transport(), [], None)
    finally:
        collect.probing.reset(token)
    s.pieces.received = 100
    s.upload.rates.extend([(0.0, 0), (1.0, 7000)])
    s.rates.extend([(0.0, 0), (1.0, 7000)])
    s.note_rates()
    s.sync_stats(save=True)
    assert not stats.load().channels
    assert stats.totals()["got"] == stats.totals()["top_up_rate"] == 0
    assert stats.totals()["peak_up"] is stats.totals()["peak_down"] is None


def test_myinfo_tells_the_top_of_the_week_and_of_the_session(monkeypatch):
    monkeypatch.setattr(cfg.upload, "enabled", True)
    monkeypatch.setattr(cfg.upload, "max_rate", 0)
    s = Swarm(fake.transport(), [], None)

    def d_and_e():
        mi = bdecode(s.myinfo())
        return mi[b"d"], mi[b"e"]

    assert d_and_e() == (0, 0)
    s.upload.rates.extend([(0.0, 0), (1.0, 3000)])
    assert d_and_e() == (3000, 0)  # before the loop notes it
    stats.note_upload_rate(9000)
    s.upload.top_rate = 4000
    assert d_and_e() == (9000, 4000)
    monkeypatch.setattr(cfg.upload, "max_rate", 5.5)
    assert d_and_e() == (5500, 4000)
    monkeypatch.setattr(cfg.upload, "enabled", False)
    assert d_and_e() == (0, 0)
