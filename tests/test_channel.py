import asyncio
import contextlib

import pytest
from tsdata import IDR, P_SLICE, PAT, PMT, pes_with_pts

from aceclient import channel
from aceclient.channel import Output, Watched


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
    monkeypatch.setattr(channel.cfg.stream, "keyframe_wait", 0.05)
    got = first_send([b"junk" + PAT + PMT + P_SLICE * 3])
    assert got == PAT + PMT + P_SLICE * 3


def test_a_viewer_behind_is_kept_until_it_stops_reading(monkeypatch):
    out = Output()
    q = asyncio.Queue()
    out.join(q)
    out.queues[q] = 0.0  # last read: long ago
    clock = [1.0, 2.0, 100.0]  # then it stays at 100
    monkeypatch.setattr(
        channel.time, "monotonic", lambda: clock.pop(0) if len(clock) > 1 else clock[0]
    )
    monkeypatch.setattr(channel.cfg.stream, "dead_after", 60)
    out(PAT + PMT + P_SLICE)  # nothing waiting yet: it gets the data
    out(P_SLICE)  # behind, but only for a moment
    assert q.qsize() == 2 and q in out.queues
    out(P_SLICE)  # and then nothing read for 100 s
    assert q not in out.queues
    assert isinstance(q.get_nowait(), ConnectionError)


def test_a_stream_looping_over_itself_is_noticed(monkeypatch):
    out = Output()  # before the clock: only the frames below read it
    clock = iter([10.0, 20.0, 30.0, 40.0])
    monkeypatch.setattr(channel.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(channel.cfg.stream, "repeat_max_skip", 1.0)
    loop = b"".join(pes_with_pts(100 + i / 25) for i in range(75))  # 3 s
    out(PAT + PMT + loop)  # new frames, at 10
    out(loop)  # the same 3 s again (too long to leave out), at 20
    out(loop)  # and again, at 30
    assert out.repeating_for(40.0) == 30.0  # nothing new since 10


def test_output_states():
    out = Output()
    assert out.state is Watched.ALONE
    q = asyncio.Queue()
    out.join(q)
    assert out.state is Watched.WATCHED
    out.leave(q)
    assert out.state is Watched.ALONE
    out.join(q)
    out.close()
    assert out.state is Watched.CLOSED and not out.queues
    out.leave(q)  # nothing moves it out of CLOSED
    assert out.state is Watched.CLOSED


def test_a_viewer_after_the_end_is_turned_away_at_once():
    out = Output()
    out(b"\x47" + bytes(187))  # something in `recent`, as a real channel has
    out.close()

    async def send(data):
        raise AssertionError("nothing should be sent")

    with pytest.raises(ConnectionError):
        asyncio.run(asyncio.wait_for(out.consume(send), 1))


def test_the_bytes_a_second_of_stream_are_measured_by_its_timestamps():
    out = Output()
    assert out.stream_rate() is None
    out(PAT + PMT)
    for i in range(100):  # 25 frames a second, a packet each
        out(pes_with_pts(100 + i / 25))
    assert out.stream_rate() == pytest.approx(188 * 25, rel=0.05)
