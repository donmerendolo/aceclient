import asyncio
import contextlib
from types import SimpleNamespace

import pytest
from fake import transport
from tsdata import IDR, P_SLICE, PAT, PMT, VIDEO_PID, packet, pes_with_pts

from aceclient import channel
from aceclient.channel import Channel, Output
from aceclient.swarm import ChannelDead
from aceclient.transport import ResolveFailed, UnknownContentId


def first_send(pieces):
    out = Output()
    for p in pieces:
        out(p)

    async def run():
        got = []

        async def send(data):
            got.append(data)
            raise asyncio.CancelledError

        with contextlib.suppress(asyncio.CancelledError):
            await out.consume(send)
        return got[0]

    return asyncio.run(run())


def test_viewer_starts_at_the_pat_before_a_keyframe():
    pieces = [P_SLICE * 3, PAT + PMT + P_SLICE, PAT + PMT + IDR + P_SLICE, P_SLICE]
    got = first_send(pieces)
    assert got == PAT + PMT + IDR + P_SLICE  # from there on


def test_without_a_keyframe_starts_at_the_first_packet(monkeypatch):
    monkeypatch.setattr(channel, "KEYFRAME_WAIT", 0.05)
    got = first_send([b"junk" + PAT + PMT + P_SLICE * 3])
    assert got == PAT + PMT + P_SLICE * 3


def test_keyframe_search_at_byte_limit_still_uses_ts_sync(monkeypatch):
    monkeypatch.setattr(channel, "MAX_START_BYTES", 3 * len(PAT))
    packets = PAT + PMT + P_SLICE * 2
    assert first_send([b"junk" + packets]) == packets
    with pytest.raises(ValueError, match="no MPEG-TS sync"):
        first_send([b"x" * (channel.MAX_START_BYTES * 2)])


def test_a_viewer_is_kept_until_it_is_viewer_backlog_behind(monkeypatch):
    """However long it reads nothing (paused, or playing what it holds); and
    then it is cut even while blocked, as one that vanished would be forever."""
    monkeypatch.setattr(channel.cfg.stream, "viewer_backlog", 5)
    blocked = []

    async def send(data):
        blocked.append(data)
        await asyncio.Event().wait()  # its player reads nothing more

    async def run():
        out = Output()  # 1 s per piece
        out(PAT + PMT + IDR)
        viewer = asyncio.create_task(out.consume(send))
        while not blocked:  # noqa: ASYNC110
            await asyncio.sleep(0)
        for _ in range(5):
            out(P_SLICE)
        await asyncio.sleep(0.01)
        kept = not viewer.done() and len(out.queues) == 1
        out(P_SLICE)
        with pytest.raises(ConnectionError, match="fell 5s of video behind"):
            await asyncio.wait_for(viewer, 1)
        return kept and not out.queues

    assert asyncio.run(run())


def test_a_blocked_viewer_ends_with_the_stream_and_can_be_cancelled():
    async def run(end):
        out, sending = Output(), asyncio.Event()

        async def send(data):
            sending.set()
            await asyncio.Event().wait()

        out(PAT + PMT + IDR)
        viewer = asyncio.create_task(out.consume(send))
        await sending.wait()
        end(out, viewer)
        try:
            await asyncio.wait_for(viewer, 1)
        finally:
            assert not out.queues

    with pytest.raises(ConnectionError, match="stream ended"):
        asyncio.run(run(lambda out, viewer: out.close()))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run(lambda out, viewer: viewer.cancel()))


def test_a_stream_looping_over_itself_is_noticed(monkeypatch):
    out = Output()  # before the clock: only the frames below read it
    now = [10.0]
    monkeypatch.setattr(channel.time, "monotonic", lambda: now[0])
    loop = b"".join(
        pes_with_pts(100 + i / 25) + packet(VIDEO_PID, b"f%d" % i, False)
        for i in range(75)
    )  # 3 s
    out(PAT + PMT + loop)  # new frames, at 10
    # silence (no data arriving at all) is a pause/stall, not repeating
    assert out.repeating_for(19.0) == 0.0
    now[0] = 20.0
    out(loop)  # the same 3 s again (left out), at 20
    now[0] = 30.0
    out(loop)  # and again, at 30
    # nothing new from 10 to the last repeated data, at 30; then silence,
    # which is no video, not more repeat
    assert out.repeating_for(40.0) == out.repeating_for(90.0) == 20.0


def test_repeat_log_distinguishes_shifted_clock_and_prelude(caplog):
    def vf(pts, pic):
        return pes_with_pts(pts) + packet(VIDEO_PID, pic, False)

    out = Output("1a2b3c4d")
    with caplog.at_level("WARNING", logger="ace"):
        out(PAT + PMT + b"".join(vf(100 + i / 25, b"f%d" % i) for i in range(60)))
        # Shifted-clock repeat (+10.0 s)
        out(
            b"".join(vf(110 + i / 25, b"f%d" % i) for i in range(10, 60))
            + b"".join(vf(110 + i / 25, b"new %d" % i) for i in range(60, 65))
        )
        # Unseen prelude back to 90 s, then reaches frames 60..64 already sent
        out(
            b"".join(vf(90 + i / 25, b"pre %d" % i) for i in range(25))
            + b"".join(vf(110 + i / 25, b"new %d" % i) for i in range(60, 65))
            + b"".join(vf(110 + i / 25, b"end %d" % i) for i in range(65, 70))
        )
    msgs = [r.getMessage() for r in caplog.records]
    assert any(
        "the emitter re-sent 2.0s it had already sent (remux, clock shifted +10.0s): left out"
        in m
        for m in msgs
    )
    assert any(
        "the stream reached " in m and "it had already sent: left out" in m
        for m in msgs
    )
    assert out.remux_repeats == 1
    assert out.repeats == 1
    assert out.repeat_secs > 2.0


def test_output_closed_state_and_recent_cap(monkeypatch):
    out = Output()
    assert not out.closed
    q = asyncio.Queue()
    out.join(q)
    assert q in out.queues
    out.leave(q)
    assert not out.queues and not out.closed
    out.join(q)
    out.close()
    assert out.closed and not out.queues
    out.leave(q)  # stays closed
    assert out.closed

    # burst at the same timestamp still bounds recent to backlog()
    out2 = Output()
    monkeypatch.setattr(channel.cfg.stream, "viewer_backlog", 3.0)
    for _ in range(10):
        out2(PAT + PMT + P_SLICE)
    assert len(out2.recent) <= out2.backlog()


def test_a_viewer_after_the_end_is_turned_away_at_once():
    out = Output()
    out(b"\x47" + bytes(187))  # something in `recent`, as a real channel has
    out.close()

    async def send(data):
        raise AssertionError("nothing should be sent")

    with pytest.raises(ConnectionError):
        asyncio.run(asyncio.wait_for(out.consume(send), 1))


def test_another_content_id_of_an_open_stream_shares_its_channel(monkeypatch):
    def transport(cid):  # the same stream, another file: another content id
        return SimpleNamespace(content_id=cid, infohash=b"i" * 20, name="x")

    monkeypatch.setattr(channel, "load_source", transport)
    monkeypatch.setattr(channel, "live_index", lambda: None)
    record = SimpleNamespace(ids=["a" * 40])
    open_chan = SimpleNamespace(t=transport("a" * 40), record=record)
    open_chan.also = lambda t: Channel.also(open_chan, t)

    async def run():
        return await Channel.open("b" * 40, False, lambda ih: open_chan)

    assert asyncio.run(run()) is open_chan
    assert record.ids == ["a" * 40, "b" * 40]  # /live shows both


def test_an_id_no_server_knows_is_not_asked_about_again(monkeypatch, tmp_path):
    from aceclient.resolver import Resolver

    monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
    monkeypatch.setattr(channel, "resolver", Resolver())
    monkeypatch.setattr(channel, "live_index", lambda: None)
    asked = []

    def unknown(cid):
        asked.append(cid)
        raise UnknownContentId(cid)

    monkeypatch.setattr(channel, "load_source", unknown)
    for error in (UnknownContentId, ChannelDead):  # asked once, then known
        with pytest.raises(error):
            asyncio.run(Channel.open("c" * 40))
    assert asked == ["c" * 40]


@pytest.mark.parametrize(
    ("kept", "error", "failures"),
    [
        (False, None, 0),
        (False, UnknownContentId, 0),
        (False, ValueError, 0),  # an answer too, if not a live stream
        (True, None, 1),  # read from disk: the servers weren't asked
        (True, ValueError, 1),
    ],
)
def test_only_an_answer_from_the_servers_ends_their_outage(
    monkeypatch, kept, error, failures
):
    def load(cid):
        if error:
            raise error(cid)
        return SimpleNamespace(content_id=cid, infohash=b"i" * 20, name="x")

    monkeypatch.setattr(channel, "load_source", load)
    monkeypatch.setattr(channel, "live_index", lambda: None)
    monkeypatch.setattr(channel, "have_transport", lambda cid: kept)
    channel.resolver.outage(ResolveFailed("no answer"))
    channel.resolver.down_until = 0.0  # the pause is over
    open_chan = SimpleNamespace(also=lambda t: None)
    with pytest.raises(error) if error else contextlib.nullcontext():
        asyncio.run(Channel.open("d" * 40, False, lambda ih: open_chan))
    assert channel.resolver.failures == failures


def test_what_the_timeline_sees_is_kept_for_collect(monkeypatch):
    kept = []
    monkeypatch.setattr(channel.collect, "output_event", lambda *a: kept.append(a))
    out = Output("abababab")
    out.timeline.feed = lambda data: (data, [("ahead", 9.9)])
    out(b"x")  # not a channel's yet: nothing to say whose
    out.infohash = bytes(20)
    out(b"x")
    assert kept == [(bytes(20), "ahead", 9.9)]


def test_the_recording_starts_where_a_viewer_does():
    out, got = Output(), []
    out.recorder = SimpleNamespace(out=got.append)
    for p in [P_SLICE * 3, PAT + PMT + P_SLICE, PAT + PMT + IDR + P_SLICE, P_SLICE]:
        out(p)
    assert b"".join(got) == PAT + PMT + IDR + P_SLICE + P_SLICE


def test_channel_open_and_also_merge_trackers_from_same_infohash(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from aceclient import channel

    t1 = SimpleNamespace(
        content_id="a" * 40,
        infohash=b"\x01" * 20,
        name="Ch",
        piece_len=65536,
        bitrate=100000,
        trackers=["udp://t1:1"],
    )
    t2 = SimpleNamespace(
        content_id="b" * 40,
        infohash=b"\x01" * 20,
        name="Ch",
        piece_len=65536,
        bitrate=100000,
        trackers=["udp://t3:1"],
    )
    created = []

    class FakeChannel(channel.Channel):
        def __init__(self, t, index):
            self.t = t
            self.record = SimpleNamespace(ids=[t.content_id])
            created.append(self)

    monkeypatch.setattr(
        channel, "load_source", lambda src: t1 if src == t1.content_id else t2
    )
    monkeypatch.setattr(channel, "live_index", dict)
    monkeypatch.setattr(channel, "have_transport", lambda cid: True)
    monkeypatch.setattr(
        channel.resolver, "trackers_for", lambda ih: ["udp://t1:1", "udp://t2:1"]
    )
    ch = asyncio.run(FakeChannel.open(t1.content_id))
    assert ch.t.trackers == ["udp://t1:1", "udp://t2:1"]
    ch2 = asyncio.run(FakeChannel.open(t2.content_id, open_one=lambda ih: ch))
    assert ch2 is ch
    assert ch.t.trackers == ["udp://t1:1", "udp://t2:1", "udp://t3:1"]


def test_recent_keeps_start_behind_pieces_even_across_wall_clock_pause(monkeypatch):
    monkeypatch.setattr(channel.cfg.stream, "start_behind", 10.0)
    monkeypatch.setattr(channel.cfg.stream, "viewer_backlog", 20.0)
    clock = [0.0]
    monkeypatch.setattr(channel.time, "monotonic", lambda: clock[0])
    out = Output(secs=lambda: 2.0)  # 10 s / 2 s = 5 pieces kept
    for _ in range(5):
        out(PAT + PMT + P_SLICE)
    # 40 s emitter pause (wall clock jumps way past start_behind): recent must
    # still keep its 5 pieces of video instead of wiping the cushion for new viewers
    clock[0] = 40.0
    out(P_SLICE)
    assert len(out.recent) == 5


def test_concurrent_open_for_same_infohash_reuses_channel_after_trackers_await(
    monkeypatch,
):
    import threading

    t1 = SimpleNamespace(
        content_id="a" * 40,
        infohash=b"\x02" * 20,
        name="Ch",
        piece_len=65536,
        bitrate=100000,
        trackers=["udp://t1:1"],
    )
    t2 = SimpleNamespace(
        content_id="b" * 40,
        infohash=b"\x02" * 20,
        name="Ch",
        piece_len=65536,
        bitrate=100000,
        trackers=["udp://t2:1"],
    )
    opened = {}
    barrier = threading.Barrier(2)

    class FakeChannel(channel.Channel):
        def __init__(self, t, index):
            self.t = t
            self.record = SimpleNamespace(ids=[t.content_id])
            opened[t.infohash] = self

    monkeypatch.setattr(
        channel, "load_source", lambda src: t1 if src == t1.content_id else t2
    )
    monkeypatch.setattr(channel, "live_index", dict)
    monkeypatch.setattr(channel, "have_transport", lambda cid: True)

    def sync_trackers(ih):
        barrier.wait(timeout=2.0)  # force both coroutines to overlap across await
        return ["udp://extra:1"]

    monkeypatch.setattr(channel.resolver, "trackers_for", sync_trackers)

    async def run():
        return await asyncio.gather(
            FakeChannel.open(t1.content_id, open_one=opened.get),
            FakeChannel.open(t2.content_id, open_one=opened.get),
        )

    c1, c2 = asyncio.run(run())
    assert c1 is c2
    assert set(c1.record.ids) == {t1.content_id, t2.content_id}


@pytest.mark.parametrize("network_error", [False, True])
def test_infohash_failure_reuses_channel_opened_while_resolving(
    monkeypatch, network_error
):
    from aceclient import metadata, status

    t = transport()
    opened = {}
    monkeypatch.setattr(status, "records", {})
    monkeypatch.setattr(channel, "live_index", dict)

    async def no_peer(ih, extra):
        record, _ = status.opened(t)
        opened[t.infohash] = SimpleNamespace(record=record)
        if network_error:
            raise ResolveFailed("trackers unavailable")
        raise metadata.NoPeerHasIt("no peer had it")

    monkeypatch.setattr(channel, "resolve_infohash", no_peer)
    ch = asyncio.run(Channel.open(f"infohash:{t.infohash.hex()}", open_one=opened.get))
    assert ch is opened[t.infohash]
    (card,) = status.view()["channels"]
    assert card["id"] == t.content_id and card["closed"] is None


def test_an_infohash_no_peer_has_is_a_dead_channel_with_a_card(monkeypatch):
    from aceclient import metadata, status

    async def no_peer(ih, extra):
        raise metadata.NoPeerHasIt("no peer had it")

    monkeypatch.setattr(status, "records", {})
    monkeypatch.setattr(channel, "resolve_infohash", no_peer)
    ih = "c" * 40
    monkeypatch.setattr(channel, "live_index", dict)
    with pytest.raises(ChannelDead):
        asyncio.run(Channel.open(f"infohash:{ih}"))
    (card,) = status.view()["channels"]
    assert card["id"] == ih and card["closed"] and card["name"] == f"infohash:{ih}"
    assert card["end"] == "ended: no peer had it"
    assert [e["text"] for e in card["events"]][1:] == [
        "not in Ace's index of live channels",
        "no peer gave its transport file: no channel",
    ]
    # listed in Ace's index some time: its card has the name the index gave it
    monkeypatch.setattr(channel, "name_of", {ih: "Sports One"}.get)
    with pytest.raises(ChannelDead):
        asyncio.run(Channel.open(f"infohash:{ih}"))
    (card,) = status.view()["channels"]
    assert card["name"] == "Sports One"


def test_a_closed_channel_lets_go_of_its_video_at_once():
    # its parts refer to each other: what they hold would wait for Python's
    # cycle collector, which can take many minutes to come by
    async def run():
        chan = Channel(transport(name="x", trackers=[]), None)
        await asyncio.sleep(0)
        pieces, upload = chan.swarm.pieces, chan.swarm.upload
        held = upload.store, pieces.chunks, pieces.done, chan.out.recent
        upload.store[1] = (0, b"piece")
        pieces.chunks[2], pieces.done[3] = {0: (b"chunk", None)}, b"piece"
        chan.out.recent.append(b"piece")
        chan.task.cancel()
        await asyncio.gather(chan.task, return_exceptions=True)
        await asyncio.sleep(0)  # its done callback
        return held

    assert not any(asyncio.run(run()))


def test_how_the_session_went_goes_to_its_recording_and_collect(monkeypatch):
    recorded, collected = [], []
    recorder = SimpleNamespace(
        close=recorded.append, line=lambda r: None, wire=lambda *a, **k: None
    )
    monkeypatch.setattr(channel, "wanted", lambda cid: True)
    monkeypatch.setattr(channel, "Recorder", lambda t: recorder)
    monkeypatch.setattr(channel.collect, "channel", lambda *a: collected.append(a))

    async def run():
        chan = Channel(transport(name="x", trackers=[]), None)
        await asyncio.sleep(0)
        sw, out = chan.swarm, chan.out
        sw.opened_at -= 60
        sw.video_at = sw.opened_at + 1.23456
        sw.pieces.received, sw.upload.uploaded = 3000, 1000
        sw.top_rate, sw.upload.top_rate = 900, 400
        sw.stalls.total_stalls, sw.stalls.total_secs = 2, 7.54
        out.repeats, out.remux_repeats, out.repeat_secs = 3, 1, 12.46
        opened = chan.record.opened
        chan.task.cancel()
        await asyncio.gather(chan.task, return_exceptions=True)
        await asyncio.sleep(0)  # its done callback
        return chan.t, opened

    t, opened = asyncio.run(run())
    (summary,) = recorded
    end = "closed: no viewers left"
    assert collected == [(t, opened, pytest.approx(1.23456), end, summary)]
    assert 60 <= summary.pop("secs") < 70 and summary.pop("closed") >= opened
    assert summary == {
        "opened": opened,
        "video_after": 1.235,
        "end": end,
        "got": 3000,
        "sent": 1000,
        "ratio": 0.333,
        "top_down_rate": 900,
        "top_up_rate": 400,
        "stalls": 2,
        "stall_secs": 7.5,
        "repeats": 3,
        "remux_repeats": 1,
        "repeat_secs": 12.5,
    }


def test_a_channel_closed_with_no_swarm_still_has_a_summary():
    record = SimpleNamespace(swarm=None, out=None, opened=100.0)
    s = Channel.summary(SimpleNamespace(record=record), None, "ended: x")
    assert s["secs"] > 0 and s["video_after"] is None and s["ratio"] is None
    assert (s["got"], s["stalls"], s["stall_secs"], s["repeats"]) == (0, 0, 0.0, 0)


def test_what_is_kept_for_viewers_is_a_view_of_the_pieces():
    # the pieces are in memory to upload: their video isn't kept a second time
    video = (
        PAT
        + PMT
        + b"".join(
            pes_with_pts(100 + i / 25) + packet(VIDEO_PID, b"f%d" % i, False)
            for i in range(60)
        )
    )
    again = video[2 * 188 + 20 * 376 :]  # frames 20 to 59 sent again
    video += again + pes_with_pts(102.4) + packet(VIDEO_PID, b"f60", False)
    pieces = [video[i : i + 5000] for i in range(0, len(video), 5000)]
    out, plain = Output(), Output()
    for p in pieces:
        out(memoryview(p))
    views = [x for parts in out.recent for x in parts if isinstance(x, memoryview)]
    assert len(views) >= 4 and all(any(v.obj is p for p in pieces) for v in views)
    sent = b"".join(x for parts in out.recent for x in parts)
    assert sent == b"".join(plain.timeline.feed(p)[0] for p in pieces)  # none lost
