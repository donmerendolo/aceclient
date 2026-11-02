import asyncio
import contextlib

from aceclient import channel
from aceclient.channel import Output
from aceclient.ts import H264, HEVC, KeyframeFinder, is_keyframe

PMT_PID, VIDEO_PID = 0x1000, 0x100


def packet(pid, payload, pusi=True):
    head = bytes([0x47, (0x40 if pusi else 0) | pid >> 8, pid & 0xFF, 0x10])
    return head + payload[:184].ljust(184, b"\xff")


PAT = packet(
    0, bytes([0, 0x00, 0xB0, 13, 0, 1, 0xC1, 0, 0, 0, 1, 0xF0, 0x00]) + bytes(4)
)
PMT = packet(
    PMT_PID,
    bytes([0, 0x02, 0xB0, 18, 0, 1, 0xC1, 0, 0, 0xE1, 0x00, 0xF0, 0x00])
    + bytes([H264, 0xE1, 0x00, 0xF0, 0x00])
    + bytes(4),
)


def video(nal):
    pes = b"\x00\x00\x01\xe0\x00\x00\x80\x00\x00" + b"\x00\x00\x00\x01" + bytes([nal])
    return packet(VIDEO_PID, pes)


P_SLICE, IDR = video(0x41), video(0x65)  # 0x41 would be an HEVC VPS header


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


def test_keyframes_are_judged_by_the_codec():
    es = b"\x00\x00\x01\x41"  # H.264 P slice; as HEVC it would read as a VPS
    assert not is_keyframe(es, H264)
    assert is_keyframe(es, HEVC)
    f = KeyframeFinder()
    assert f.feed(PAT + PMT + P_SLICE * 3) is None
    assert f.feed(IDR) is not None


def test_a_viewer_behind_is_kept_until_it_stops_reading(monkeypatch):
    out = Output()
    q = asyncio.Queue()
    out.queues[q] = 0.0  # last read: long ago
    clock = iter([1.0, 2.0, 100.0])
    monkeypatch.setattr(channel.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(channel.cfg.stream, "dead_after", 60)
    out(PAT + PMT + P_SLICE)  # nothing waiting yet: it gets the data
    out(P_SLICE)  # behind, but only for a moment
    assert q.qsize() == 2 and q in out.queues
    out(P_SLICE)  # and then nothing read for 100 s
    assert q not in out.queues
    assert isinstance(q.get_nowait(), ConnectionError)


def pes_with_pts(seconds):
    pts = int(seconds * 90000)
    stamp = bytes(
        [
            0x21 | (pts >> 29 & 0x0E),
            pts >> 22 & 0xFF,
            pts >> 14 & 0xFE | 1,
            pts >> 7 & 0xFF,
            pts << 1 & 0xFE | 1,
        ]
    )
    return packet(VIDEO_PID, b"\x00\x00\x01\xe0\x00\x00\x80\x80\x05" + stamp)


def test_timeline_tells_repeats_and_gaps_apart_from_reordering():
    from aceclient.ts import Timeline

    t = Timeline()
    frames = [pes_with_pts(s) for s in (100, 100.2, 100.12, 100.24)]  # B-frames
    stream = PAT + PMT + b"".join(frames)
    a, events = t.feed(stream[:500])
    b, more = t.feed(stream[500:])
    assert a + b == stream and events == more == []  # split packets: all of it
    assert t.feed(pes_with_pts(110))[1] == [("ahead", 9.76)]


def test_a_repeated_stretch_is_left_out():
    from aceclient.ts import Timeline

    t = Timeline()
    first = b"".join(pes_with_pts(100 + i / 25) + P_SLICE for i in range(50))
    assert t.feed(PAT + PMT + first)[1] == []
    repeat = b"".join(pes_with_pts(100.8 + i / 25) + P_SLICE for i in range(30))
    new = b"".join(pes_with_pts(102 + i / 25) + P_SLICE for i in range(5))
    out, events = t.feed(repeat + new)
    assert out == new and events == [("repeat", 1.16)]


def test_timestamps_going_back_to_new_frames_pass_through():
    from aceclient.ts import Timeline

    t = Timeline()
    t.feed(PAT + PMT + b"".join(pes_with_pts(100 + i / 25) for i in range(50)))
    other = pes_with_pts(70.01) + P_SLICE  # never sent: a new source
    out, events = t.feed(other)
    assert out == other and events == [("back", -31.95)]


def test_new_frames_just_before_the_top_end_a_repeat_quietly():
    from aceclient.ts import Timeline

    t = Timeline()
    t.feed(PAT + PMT + b"".join(pes_with_pts(100 + i / 25) for i in range(50)))
    repeat = b"".join(pes_with_pts(100.8 + i / 25) for i in range(30))
    b_frame = pes_with_pts(101.94) + P_SLICE  # never sent, just before the top
    out, events = t.feed(repeat + b_frame)
    assert out == b_frame and [e for e, _ in events] == ["repeat"]


def test_audio_drifting_from_the_video_is_reported():
    from aceclient.ts import Timeline

    def audio(seconds):
        pts = int(seconds * 90000)
        stamp = bytes(
            [
                0x21 | (pts >> 29 & 0x0E),
                pts >> 22 & 0xFF,
                pts >> 14 & 0xFE | 1,
                pts >> 7 & 0xFF,
                pts << 1 & 0xFE | 1,
            ]
        )
        return packet(0x101, b"\x00\x00\x01\xc0\x00\x00\x80\x80\x05" + stamp)

    t = Timeline()
    assert t.feed(PAT + PMT + pes_with_pts(100) + audio(100.1))[1] == []
    assert t.feed(audio(104))[1] == [("apart", 4.0)]  # video stopped, audio didn't
    assert t.feed(pes_with_pts(104) + audio(104.1))[1] == [("together", 0.1)]


def test_a_re_encoded_repeat_is_still_a_repeat():
    from aceclient.ts import Timeline

    t = Timeline()
    t.feed(PAT + PMT + b"".join(pes_with_pts(100 + i / 25) + IDR for i in range(50)))
    # the same timestamps, different bytes: re-encoded on the way back
    repeat = b"".join(pes_with_pts(100.8 + i / 25) + P_SLICE for i in range(30))
    new = pes_with_pts(102) + P_SLICE
    out, events = t.feed(repeat + new)
    assert out == new and events == [("repeat", 1.16)]


def test_long_repeats_pass_through_and_memory_survives_them():
    from aceclient.ts import Timeline

    t = Timeline(max_skip=3.0)
    t.feed(PAT + PMT + b"".join(pes_with_pts(100 + i / 25) for i in range(100)))
    out, events = t.feed(pes_with_pts(100.48))  # 3.48 s back: too long to skip
    assert out and events == [("repeat shown", 3.48)]
    t.feed(b"".join(pes_with_pts(100.48 + i / 25) for i in range(1, 26)))
    # back to frames only the first run had: still remembered, so left out
    out, events = t.feed(pes_with_pts(100.2))
    assert out == b"" and events == [("repeat", 1.28)]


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
