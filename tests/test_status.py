import asyncio
import contextvars
import json
import logging
from types import SimpleNamespace

import fake
from netutil import connect, free_port

from aceclient import stats, status
from aceclient.config import cfg
from aceclient.swarm import Swarm
from aceclient.writer import state

log = logging.getLogger("ace")


def transport(cid):
    return SimpleNamespace(content_id=cid, name=f"  Channel {cid[0]} ")


def test_each_channel_keeps_its_own_log_lines(monkeypatch):
    monkeypatch.setattr(status, "records", {})
    logging.getLogger().addHandler(status.capture)
    try:

        async def channel(cid):
            _, context = status.opened(transport(cid))
            context.run(log.info, "%s: hello", cid[:8])
            await asyncio.create_task(peer(cid), context=context)
            log.info("the opener's, not the channel's")

        async def peer(cid):  # a task the channel starts: logs as the channel's
            log.warning("peer of %s", cid[:8])

        async def main():
            await asyncio.gather(channel("a" * 40), channel("b" * 40))
            log.info("not any channel's")

        old = logging.getLogger().level
        logging.getLogger().setLevel(logging.INFO)
        contextvars.copy_context().run(asyncio.run, main())
    finally:
        logging.getLogger().setLevel(old)
        logging.getLogger().removeHandler(status.capture)
    a = [text for _, _, _, text in status.records["a" * 40].events]
    assert a == ["aaaaaaaa: hello", "peer of aaaaaaaa"]
    assert status.records["b" * 40].name == "Channel b"


def test_only_the_last_closed_channels_are_kept(monkeypatch):
    monkeypatch.setattr(status, "records", {})
    monkeypatch.setattr(status, "CLOSED", 2)
    for c in "abcd":
        r, _ = status.opened(transport(c * 40))
        r.close("closed: no viewers left")
    assert sorted(k[0] for k in status.records) == ["c", "d"]
    v = status.view()
    assert v["refresh"] == status.REFRESH
    assert [c["end"] for c in v["channels"]] == ["closed: no viewers left"] * 2


def test_the_page_and_its_data_are_served(monkeypatch, caplog):
    from aceclient import server

    monkeypatch.setattr(status, "records", {})
    status.opened(transport("e" * 40))
    monkeypatch.setattr(cfg.server, "port", free_port())
    monkeypatch.setattr(cfg.server, "bind", "127.0.0.1")

    async def get(target):
        r, w = await connect(cfg.server.port)
        w.write(f"GET {target} HTTP/1.1\r\n\r\n".encode())
        await w.drain()
        data = await r.read()
        w.close()
        return data

    async def main():
        task = asyncio.create_task(server.serve_http())
        try:
            return await get("/status"), await get("/status.json")
        finally:
            task.cancel()

    with caplog.at_level(logging.DEBUG, logger="ace"):
        page, data = asyncio.run(main())
    # asked every few seconds: only in the debug log
    assert all(
        r.levelno == logging.DEBUG for r in caplog.records if "status" in r.message
    )
    assert any("/status.json" in r.message for r in caplog.records)
    assert page.startswith(b"HTTP/1.1 200 OK") and b"<title>aceclient</title>" in page
    body = json.loads(data.split(b"\r\n\r\n", 1)[1])
    assert body["channels"][0]["name"] == "Channel e"


def test_the_newest_channels_go_first(monkeypatch):
    monkeypatch.setattr(status, "records", {})
    clock = [1000.0]
    monkeypatch.setattr(status.time, "time", lambda: clock[0])
    for c in "abcd":  # opened in this order, a second apart
        status.opened(transport(c * 40))
        clock[0] += 1
    status.records["a" * 40].close("closed: no viewers left")  # at 1004
    clock[0] += 1
    status.records["c" * 40].close("closed: no viewers left")  # at 1005
    v = status.view()
    # open: the newest first; then closed: the latest first
    assert [c["id"][0] for c in v["channels"]] == ["d", "b", "c", "a"]
    assert v["now"] == clock[0]


def test_a_closed_channel_keeps_its_last_figures(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(status, "records", {})
    r, _ = status.opened(transport("e" * 40))
    r.swarm = SimpleNamespace(status=lambda now: {"state": "playing", "got": 5})
    r.out = SimpleNamespace(queues={}, repeats=2, remux_repeats=1, repeat_secs=14.34)
    r.close("closed: no viewers left")
    assert r.swarm is None  # its memory goes, its figures stay
    (c,) = status.view()["channels"]
    assert c["got"] == 5 and c["viewers"] == 0 and c["closed"]
    assert c["repeats"] == 2 and c["remux_repeats"] == 1 and c["repeat_secs"] == 14.3
    assert "repeating_for" not in c


def test_status_view_reports_announced_address(monkeypatch):
    monkeypatch.setattr(status, "records", {})
    monkeypatch.setattr(status.listener, "public_ip", None)
    monkeypatch.setattr(status.listener, "port", None)
    assert status.view()["announced"] is None

    monkeypatch.setattr(status.listener, "public_ip", "198.51.100.10")
    monkeypatch.setattr(status.listener, "port", 54321)
    assert status.view()["announced"] == "198.51.100.10:54321"


def test_status_view_exposes_active_config_warnings(monkeypatch):
    from aceclient import config

    monkeypatch.setattr(status, "records", {})
    assert status.view()["warnings"] == []
    monkeypatch.setattr(config, "warnings", ["peers.window is no longer used"])
    monkeypatch.setattr(config, "reload_error", "config.toml not reloaded: bad value")
    assert status.view()["warnings"] == [
        "peers.window is no longer used",
        "config.toml not reloaded: bad value",
    ]


def test_incremental_status_events_and_boot_resync(monkeypatch):
    monkeypatch.setattr(status, "records", {})
    r, _ = status.opened(transport("a" * 40))
    r.add_event(1000.0, "INFO", "first")

    full = status.view()
    assert full["boot"] == status.BOOT
    assert not full["channels"][0]["events_delta"]
    assert [e["text"] for e in full["channels"][0]["events"]] == ["first"]
    seq1 = full["seq"]

    # no new events since seq1 -> empty delta
    delta0 = status.view(after=seq1, boot=full["boot"])
    assert delta0["channels"][0]["events_delta"] is True
    assert delta0["channels"][0]["events"] == []
    assert delta0["seq"] == seq1

    # one new event -> only that event is returned
    r.add_event(1001.0, "WARNING", "second")
    delta1 = status.view(after=seq1, boot=full["boot"])
    assert delta1["channels"][0]["events_delta"] is True
    assert [e["text"] for e in delta1["channels"][0]["events"]] == ["second"]
    assert delta1["seq"] > seq1

    # server restart (different boot token) -> full event list returned
    resync = status.view(after=delta1["seq"], boot="deadbeef")
    assert not resync["channels"][0]["events_delta"]
    assert [e["text"] for e in resync["channels"][0]["events"]] == ["first", "second"]

    # reopening a channel bumps opened_seq -> full inherited events sent once
    r.close("closed: no viewers left")
    seq_closed = status.view(after=delta1["seq"], boot=full["boot"])["seq"]
    r2, _ = status.opened(transport("a" * 40))
    r2.add_event(1002.0, "INFO", "reopened")
    after_reopen = status.view(after=seq_closed, boot=full["boot"])
    assert not after_reopen["channels"][0]["events_delta"]
    assert [e["text"] for e in after_reopen["channels"][0]["events"]] == [
        "first",
        "second",
        "reopened",
    ]


def test_http_status_json_supports_after_and_boot(monkeypatch):
    from aceclient import server

    monkeypatch.setattr(status, "records", {})
    r, _ = status.opened(transport("f" * 40))
    r.add_event(1000.0, "INFO", "one")
    monkeypatch.setattr(cfg.server, "port", free_port())
    monkeypatch.setattr(cfg.server, "bind", "127.0.0.1")

    async def get_json(target):
        rd, wr = await connect(cfg.server.port)
        wr.write(f"GET {target} HTTP/1.1\r\n\r\n".encode())
        await wr.drain()
        data = await rd.read()
        wr.close()
        return json.loads(data.split(b"\r\n\r\n", 1)[1])

    async def main():
        task = asyncio.create_task(server.serve_http())
        try:
            first = await get_json("/status.json")
            empty = await get_json(
                f"/status.json?after={first['seq']}&boot={first['boot']}"
            )
            r.add_event(1001.0, "INFO", "two")
            second = await get_json(
                f"/status.json?after={first['seq']}&boot={first['boot']}"
            )
            bad = await get_json("/status.json?after=notanint&boot=x")
            return first, empty, second, bad
        finally:
            task.cancel()

    first, empty, second, bad = asyncio.run(main())
    assert [e["text"] for e in first["channels"][0]["events"]] == ["one"]
    assert empty["channels"][0]["events"] == []
    assert empty["channels"][0]["events_delta"] is True
    assert [e["text"] for e in second["channels"][0]["events"]] == ["two"]
    assert [e["text"] for e in bad["channels"][0]["events"]] == ["one", "two"]


def test_a_dead_infohash_and_its_channel_share_one_card(monkeypatch):
    monkeypatch.setattr(status, "records", {})
    ih = "1" * 40
    status.failed(ih, "D1", "ended: nobody gave it", [("WARNING", "no peer")])
    (card,) = status.view()["channels"]
    assert card["id"] == card["infohash"] == ih and card["name"] == "D1"

    # asked for again, and this time a peer gives its transport file
    t = transport("a" * 40)
    t.infohash = bytes.fromhex(ih)
    status.opened(t)
    (card,) = status.view()["channels"]
    assert card["id"] == "a" * 40 and card["closed"] is None
    assert [e["text"] for e in card["events"]] == ["no peer"]


def test_stats_are_up_to_date_and_written_nowhere(monkeypatch, tmp_path):
    monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
    monkeypatch.setattr(status, "records", {})
    t = fake.transport()
    stats.open_channel(t.infohash.hex()).sync(1000, 500, 60.0, 1, 4.5, 2, 1, 9.0)
    r, _ = status.opened(t)
    stats.open_channel("9" * 40, "Closed long ago")
    r.swarm = s = Swarm(t, [], None)
    s.pieces.received, s.upload.uploaded = 100, 50
    s.opened_at -= 10
    for _ in range(2):  # asked again, nothing is counted twice
        v = status.stats_view()
        by_ih = {c["infohash"]: c for c in v["channels"]}
        c = by_ih[t.infohash.hex()]
        for kept in (v["totals"], c):
            assert (kept["got"], kept["sent"]) == (1100, 550)
            assert (kept["stalls"], kept["repeats"], kept["remux_repeats"]) == (1, 2, 1)
            assert 70 <= kept["secs"] < 80
        assert c["opens"] == 2 and v["totals"]["opens"] == 3
        assert c["open"] is True and by_ih["9" * 40]["open"] is False
    assert v["refresh"] == status.STATS_REFRESH == 10.0
    assert v["totals"]["peak_up"] is None and v["totals"]["since"] > 0
    assert json.loads(json.dumps(v)) == v
    state.join()
    assert not (tmp_path / "stats.json").exists()  # asking writes nothing

    s.pieces.received = 200
    s.sync_stats()  # as on closing
    r.close("closed: no viewers left")
    c = next(c for c in status.stats_view()["channels"] if c["got"])
    assert c["open"] is False and c["got"] == 1200


def test_status_only_has_what_is_live(monkeypatch):
    monkeypatch.setattr(status, "records", {})
    r, _ = status.opened(fake.transport())
    synced = []
    r.swarm = SimpleNamespace(
        status=lambda now: {}, sync_stats=lambda *a, **kw: synced.append(kw)
    )
    v = status.view()
    assert "totals" not in v and "history" not in v["channels"][0]
    assert not synced  # asked every 2 s: it leaves the stats alone
    status.stats_view()
    assert synced == [{"save": False}]


def test_both_pages_say_the_address_and_the_warnings(monkeypatch):
    from aceclient import config

    monkeypatch.setattr(status, "records", {})
    monkeypatch.setattr(status.listener, "public_ip", "198.51.100.10")
    monkeypatch.setattr(status.listener, "port", 54321)
    monkeypatch.setattr(config, "warnings", ["peers.window is no longer used"])
    for v in (status.view(), status.stats_view()):
        assert v["announced"] == "198.51.100.10:54321"
        assert v["warnings"] == ["peers.window is no longer used"]


def test_a_channel_that_never_opened_has_no_stats(monkeypatch):
    monkeypatch.setattr(status, "records", {})
    status.failed("1" * 40, "D1", "ended: nobody gave it")
    status.opened(transport("a" * 40))  # opening: no infohash, no swarm yet
    v = status.stats_view()
    assert v["channels"] == [] and v["totals"]["opens"] == 0


def test_status_refreshes_every_2s_and_omits_updated_clock():
    assert status.REFRESH == 2.0
    html = status.page()
    assert '<span class="updated" id="updated" hidden></span>' in html
    assert 'updated: t => "updated " + t' not in html
    assert 'updated: t => "actualizado " + t' not in html
    assert "noAnswer:" in html
    assert "unreachable:" in html
