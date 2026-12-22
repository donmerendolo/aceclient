import time

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    invariant,
    precondition,
    rule,
    run_state_machine_as_test,
)
from tsdata import (
    IDR,
    P_SLICE,
    PAT,
    PMT,
    PMT_PID,
    VIDEO_PID,
    packet,
    pes,
    pes_with_pts,
)

from aceclient.timeline import MAX_FRAME, MAX_FRAMES, TAIL, Timeline
from aceclient.ts import PACKET, Marker, marker


def test_timeline_tells_repeats_and_gaps_apart_from_reordering():
    t = Timeline()
    # B-frames: shown before the frame sent ahead of them, decoded after it
    frames = [
        pes_with_pts(pts, dts)
        for pts, dts in (
            (100, 100),
            (100.2, 100.04),
            (100.12, 100.08),
            (100.24, 100.12),
        )
    ]
    stream = PAT + PMT + b"".join(frames)
    a, events = t.feed(stream[:500])
    b, more = t.feed(stream[500:])
    assert a + b == stream and events == more == []  # split packets: all of it
    new = packet(VIDEO_PID, pes_with_pts(110)[4:18] + b"new")
    assert t.feed(new)[1] == [("ahead", 9.88)]


def test_a_second_video_pid_alongside_ours_is_not_followed():
    t = Timeline()
    for k in range(250):
        t.feed(pes(0x100, 0xE0, k * 0.04) + pes(0x300, 0xE0, k * 0.04))
    assert t.pid == 0x100


def _vf(pts, pic, dts=None):
    """A video frame with distinct ES bytes, as real encoded video has."""
    return pes_with_pts(pts, dts) + packet(VIDEO_PID, pic, False)


def test_a_repeated_stretch_is_left_out():
    t = Timeline()
    first = b"".join(_vf(100 + i / 25, b"f%d" % i) for i in range(50))
    assert t.feed(PAT + PMT + first)[1] == []
    repeat = b"".join(_vf(100.8 + i / 25, b"f%d" % (20 + i)) for i in range(30))
    new = b"".join(_vf(102 + i / 25, b"f%d" % (50 + i)) for i in range(5))
    out, events = t.feed(repeat + new)
    assert out == new and events == [("repeat", 1.16)]


def test_a_clock_that_starts_over_is_new_video_not_a_repeat():
    def frame(seconds, content):  # a frame whose first bytes say what it shows
        return packet(VIDEO_PID, pes_with_pts(seconds)[4:18] + content)

    t = Timeline()
    t.feed(PAT + PMT + b"".join(frame(100 + i / 25, b"old %d" % i) for i in range(50)))
    restart = frame(0.04, b"new 0")  # the emitter's clock starts over
    assert t.feed(restart)[1] == [("back", -101.92)]
    # its new frames reach timestamps sent before: new video, sent on, and
    # counted as new (a channel that gets nothing new is closed)
    gone = b"".join(frame(i / 25, b"new %d" % i) for i in range(2, 2500, 25))
    reached = b"".join(frame(100 + i / 25, b"new again %d" % i) for i in range(50))
    fresh = t.fresh
    out, events = t.feed(gone + reached)
    assert out == gone + reached and not [e for e, _ in events if e == "repeat"]
    assert t.fresh - fresh == 100 + 50
    # the same frames again, bytes and all: a repeat, left out
    again = b"".join(frame(100 + i / 25, b"new again %d" % i) for i in range(5, 15))
    new = frame(102.5, b"newer")
    out, events = t.feed(again + new)
    assert out == new and [e for e, _ in events] == ["repeat"]


def test_a_frame_that_only_starts_like_one_sent_is_not_a_repeat():
    # an encoder that starts over twice: each time its first frames begin with
    # the same headers, at the same timestamps; only their pictures differ
    def frame(seconds, picture):
        return pes_with_pts(seconds) + packet(VIDEO_PID, picture, False)

    t = Timeline()
    t.feed(PAT + PMT + b"".join(frame(100 + i / 25, b"old %d" % i) for i in range(50)))
    first = b"".join(frame(i / 25, b"first run %d" % i) for i in range(50))
    assert [e for e, _ in t.feed(first)[1]] == ["back"]
    second = b"".join(frame(i / 25, b"second run %d" % i) for i in range(50))
    out, events = t.feed(second)
    assert out == second and [e for e, _ in events] == ["back"]


def test_timestamps_going_back_to_new_frames_pass_through():
    t = Timeline()
    t.feed(PAT + PMT + b"".join(_vf(100 + i / 25, b"f%d" % i) for i in range(50)))
    other = _vf(70.01, b"other 0") + _vf(70.05, b"other 1")  # never sent: a new source
    out, events = t.feed(other)
    assert out == other and events == [("back", -31.95)]


def test_new_frames_just_before_the_top_end_a_repeat_quietly():
    t = Timeline()
    t.feed(PAT + PMT + b"".join(_vf(100 + i / 25, b"f%d" % i) for i in range(50)))
    repeat = b"".join(_vf(100.8 + i / 25, b"f%d" % (20 + i)) for i in range(30))
    # never sent, shown just before the top but decoded after it
    b_frame = _vf(101.94, b"new b", 102.0)
    out, events = t.feed(repeat + b_frame)
    assert out == b_frame and [e for e, _ in events] == ["repeat"]


def test_audio_drifting_from_the_video_is_reported():
    audio = lambda seconds: pes(0x101, 0xC0, seconds)

    t = Timeline()
    assert t.feed(PAT + PMT + pes_with_pts(100) + audio(100.1))[1] == []
    assert t.feed(audio(104))[1] == [("apart", 4.0)]  # video stopped, audio didn't
    assert t.feed(pes_with_pts(104) + audio(104.1))[1] == [("together", 0.1)]


def test_a_gap_inside_one_piece_does_not_report_its_audio():
    audio = lambda seconds: pes(0x101, 0xC0, seconds)

    t = Timeline()
    t.feed(PAT + PMT + pes_with_pts(100) + audio(100.1))
    gap = audio(106) + pes_with_pts(106) + audio(106.1)
    assert [e for e, _ in t.feed(gap)[1]] == ["ahead"]
    assert not t.av_apart


def test_repeats_not_skipped_pass_through_and_memory_survives_them():
    t = Timeline(skip_ahead=lambda seconds, ends: seconds < 3)  # only short ones
    t.feed(PAT + PMT + b"".join(_vf(100 + i / 25, b"f%d" % i) for i in range(100)))
    # 3.48 s back: not skipped. Told once two consecutive frames are in
    out, events = t.feed(_vf(100.48, b"f12"))
    assert out == b"" and events == []
    out, events = t.feed(_vf(100.52, b"f13") + _vf(100.56, b"f14"))
    assert out and events == [("repeat shown", 3.48)]
    t.feed(b"".join(_vf(100.48 + i / 25, b"f%d" % (12 + i)) for i in range(3, 26)))
    # back to frames only the first run had: still remembered, so left out
    out, events = t.feed(_vf(100.2, b"f5") + _vf(100.24, b"f6") + _vf(100.28, b"f7"))
    assert out == b"" and events == [("repeat", 1.28)]


def test_a_long_repeat_is_left_out_when_its_rest_is_skipped():
    told = []

    def skip_ahead(seconds, ends):
        told.append(seconds)
        return seconds > 25  # the swarm skips the rest of this one

    t = Timeline(skip_ahead=skip_ahead)
    t.feed(PAT + PMT + b"".join(_vf(100 + i / 25, b"f%d" % i) for i in range(1000)))
    long_one = b"".join(
        _vf(110 + i / 25, b"f%d" % (250 + i)) for i in range(10)
    )  # 29.96 s back
    out, events = t.feed(long_one)
    assert out == b"" and events == [("repeat", 29.96)] and told == [29.96]
    # the swarm skipped further on than where the stream went on: said so
    later = _vf(150, b"later 0") + _vf(150.04, b"later 1")
    out, events = t.feed(later)
    assert out == later and events == [("overshot", 10.04)]


def test_a_long_repeat_passes_on_when_its_rest_is_not_skipped():
    t = Timeline(skip_ahead=lambda seconds, ends: False)
    t.feed(PAT + PMT + b"".join(_vf(100 + i / 25, b"f%d" % i) for i in range(1000)))
    again = b"".join(_vf(110 + i / 25, b"f%d" % (250 + i)) for i in range(10))
    out, events = t.feed(again)
    assert out == again and events == [("repeat shown", 29.96)]


def test_a_repeat_is_cut_out_with_the_packets_its_frames_start_with():
    def frame(i):  # as a muxer sends it: PAT and audio, then the video
        return PAT + pes(0x101, 0xC0, 100 + i / 25) + _vf(100 + i / 25, b"f%d" % i)

    t = Timeline()
    t.feed(PAT + PMT + b"".join(frame(i) for i in range(150)))
    repeat = b"".join(frame(i) for i in range(10, 40))  # 5.6 s back
    new = b"".join(frame(i) for i in range(150, 155))
    out, events = t.feed(repeat + new)
    assert out == new and [e for e, _ in events] == ["repeat"]  # its audio is it too


def test_a_repeats_audio_says_nothing_about_the_stream_going_on():
    def frame(i, sound=None):  # PAT and audio, then the video
        at = 100 + i / 25
        return (
            PAT + pes(0x101, 0xC0, at if sound is None else sound) + _vf(at, b"f%d" % i)
        )

    t = Timeline()
    t.feed(PAT + PMT + b"".join(frame(i) for i in range(150)))  # up to 105.96 s
    assert [e for e, _ in t.feed(pes(0x101, 0xC0, 110.5))[1]] == ["apart"]
    # a repeat, its audio with its video: the stream's audio is still apart
    repeat = b"".join(frame(i) for i in range(140, 150))
    out, events = t.feed(repeat)
    assert out == b"" and [e for e, _ in events] == ["repeat"]
    assert t.av_apart


def test_a_repeat_that_cut_a_frame_short_gives_the_frame_back_whole():
    def frame(i):  # a frame of three packets, each with bytes of its own
        rest = b"".join(
            packet(VIDEO_PID, b"frame %d part %d" % (i, k), False) for k in (1, 2)
        )
        return pes_with_pts(100 + i / 25) + rest

    stream = PAT + PMT + b"".join(frame(i) for i in range(160))
    cut = len(PAT + PMT + b"".join(frame(i) for i in range(150))) + 188 + 24
    # the emitter stops 24 bytes into frame 150's second packet, re-sends 4.4 s
    # from frame 40 on up to that very byte, and goes on from there
    start = len(PAT + PMT + b"".join(frame(i) for i in range(40)))
    sent = stream[:cut] + stream[start:]
    t = Timeline(memory=300.0)
    out = b"".join(t.feed(sent[k : k + 1000])[0] for k in range(0, len(sent), 1000))
    assert out == stream  # frame 150 whole, nothing of the repeat


def test_after_a_jump_the_stream_goes_on_at_a_keyframe():
    t = Timeline()
    before = PAT + PMT + pes_with_pts(100) + P_SLICE
    assert t.feed(before)[0] == before
    t.jumped()
    # the pieces after the jump start mid-packet, in a frame whose start never came
    mid = P_SLICE[50:] + P_SLICE + pes_with_pts(130) + P_SLICE
    keyframe = PAT + PMT + pes_with_pts(130.5) + IDR + P_SLICE
    assert t.feed(mid)[0] == b""  # nothing until a keyframe
    out, events = t.feed(keyframe)
    assert out == keyframe and [e for e, _ in events] == ["ahead"]


def test_a_repeat_shorter_than_a_second_is_left_out_too():
    t = Timeline()
    t.feed(PAT + PMT + b"".join(_vf(100 + i / 25, b"f%d" % i) for i in range(50)))
    repeat = b"".join(_vf(100 + i / 25, b"f%d" % i) for i in range(40, 50))
    new = _vf(102, b"f50")
    out, events = t.feed(repeat + new)
    assert out == new and events == [("repeat", 0.36)]


def test_the_swarm_is_told_where_a_repeat_ends():
    def frame(i):
        rest = packet(VIDEO_PID, b"frame %d" % i, False)
        return pes_with_pts(100 + i / 25) + rest

    told = []
    t = Timeline(skip_ahead=lambda seconds, ends: told.append(ends))
    stream = PAT + PMT + b"".join(frame(i) for i in range(160))
    cut = len(PAT + PMT + b"".join(frame(i) for i in range(150))) + 24
    sent = t.feed(stream[:cut])[0]  # cut off 24 bytes into frame 150
    piece = stream[len(PAT + PMT + b"".join(frame(i) for i in range(40))) :]
    t.feed(piece)  # a repeat from frame 40 on, then the rest
    # the tail passed on before the repeat is right there in the piece
    (ends,) = told
    assert piece[ends : ends + 4 * 188] == sent[-4 * 188 :]


def test_a_repeat_that_starts_before_the_first_frame_sent_is_left_out_too():
    # joined at frame 40; the emitter is cut off in frame 150 and re-sends from
    # frame 10: frames 10-39 were never sent (they go out), 40-149 were (left out)
    def frame(i):
        return pes_with_pts(100 + i / 25) + packet(VIDEO_PID, b"frame %d" % i, False)

    def frames(a, b):
        return b"".join(frame(i) for i in range(a, b))

    told = []
    t = Timeline(skip_ahead=lambda seconds, ends: told.append((seconds, ends)) or 1)
    sent = t.feed(PAT + PMT + frames(40, 150) + frame(150)[:24])[0]
    piece = frames(10, 151) + frames(151, 160)
    out, events = t.feed(piece)
    assert [e for e, _ in events] == ["back", "repeat"]
    assert out.startswith(frames(10, 40)) and out.endswith(frames(151, 160))
    assert b"frame 40" not in out and b"frame 149" not in out
    ((seconds, ends),) = told
    assert seconds == 4.36  # from frame 149, the newest sent, back to frame 40
    # where the copy reaches the tail sent before the cut, as for any repeat
    assert piece[ends : ends + 4 * 188] == sent[-4 * 188 :]


@pytest.mark.parametrize("shift", [0, -90])
def test_a_repeat_from_before_the_first_frame_goes_on_at_a_keyframe(shift):
    # as above, with a keyframe every 25 frames: the frames after the cut refer
    # to those since frame 125, which the player no longer has after frame 39
    def frame(i, off=0):
        head = pes_with_pts(100 + off + i / 25)
        if i % 25 == 0:  # an adaptation field with the random access indicator
            head = head[:3] + b"\x30\x01\x40" + head[4:-2]
        return head + packet(VIDEO_PID, b"frame %d" % i, False)

    def frames(a, b, off=0):
        return b"".join(frame(i, off) for i in range(a, b))

    told = []
    t = Timeline(skip_ahead=lambda seconds, ends: told.append(seconds) or True)
    first = PAT + PMT + frames(40, 140) + frame(140)[:188]
    copy = frames(10, 160, shift)
    out = t.feed(first)[0] + t.feed(copy)[0]
    assert out == first + frames(10, 40, shift) + frames(125, 160, shift)
    assert told == [3.4]  # from frame 40 to 125: what is left out


def test_a_repeats_end_is_not_mistaken_for_filler_in_its_frames():
    # frames padded with the same filler: the last bytes sent before the cut are
    # in every frame of the copy
    fill = packet(VIDEO_PID, b"", False) * 8

    def frames(a, b):
        return b"".join(_vf(100 + i / 25, b"f%d" % i) + fill for i in range(a, b))

    stream = PAT + PMT + frames(0, 60)
    cut = len(PAT + PMT + frames(0, 49)) + 7 * PACKET  # in frame 49's filler
    sent = stream[:cut] + frames(20, 60)
    t, out, events = Timeline(), b"", []
    for k in range(0, len(sent), 20_000):
        data, more = t.feed(sent[k : k + 20_000])
        out, events = out + data, events + more
    assert [e for e, _ in events] == ["repeat"]
    # frame 49 may get some filler twice, nothing else
    assert out.startswith(stream[:cut]) and out.endswith(frames(50, 60))
    assert set(out[cut : -len(frames(50, 60))]) <= set(fill)


def test_a_clock_starting_over_from_far_is_not_a_jump_ahead():
    # more than half the 33-bit clock back: "43326 s ahead" in a recording
    t = Timeline()
    t.feed(PAT + PMT + _vf(52147, b"a") + _vf(52147.04, b"b"))
    assert t.feed(_vf(30, b"c") + _vf(30.04, b"d"))[1] == [("back", -52117.04)]
    # the clock wrapping is no jump, and one across it is still ahead
    t = Timeline()
    t.feed(PAT + PMT + _vf(95440, b"a"))
    assert t.feed(_vf(6, b"b") + _vf(6.04, b"c"))[1] == [
        ("ahead", pytest.approx(9.72, abs=0.01))
    ]


def test_a_second_copy_right_after_the_first_is_skipped_too():
    # an emitter that re-sends the same stretch twice in a row, and whose copies
    # don't end on the bytes sent before the cut: each copy has its pieces skipped
    def frame(i):
        return pes_with_pts(100 + i / 25) + packet(VIDEO_PID, b"frame %d" % i, False)

    def frames(a, b):
        return b"".join(frame(i) for i in range(a, b))

    told = []
    t = Timeline(skip_ahead=lambda seconds, ends: told.append(seconds) or True)
    t.feed(PAT + PMT + frames(0, 400))
    out, events = t.feed(frames(40, 398) + frames(40, 400) + frames(400, 410))
    assert out == frames(400, 410)
    assert [e for e, _ in events] == ["repeat", "repeat"] and told == [14.36, 14.36]


def test_the_piece_landed_on_says_if_the_copy_ended_before_it():
    def frame(i):
        return pes_with_pts(100 + i / 25) + packet(VIDEO_PID, b"frame %d" % i, False)

    def frames(a, b):
        return b"".join(frame(i) for i in range(a, b))

    t = Timeline(skip_ahead=lambda seconds, ends: True)
    t.feed(PAT + PMT + frames(0, 150))
    assert t.feed(frames(40, 60))[1] == [("repeat", 4.36)]  # left out from here
    # the piece holding the end of the copy: the stream goes on in it
    assert t.landing(frames(140, 150) + frames(150, 160)) is None
    # still the copy, 1.96 s before the cut: the end is further on
    assert t.landing(frames(100, 120)) == (-1.96, 0.76)
    # the copy ended in a piece before: its video 3 s past the cut, 0.76 s of it
    assert t.landing(frames(225, 245)) == (3.04, 0.76)
    # from before the copy started: the clock started over, so it ended before too
    assert t.landing(frames(-2000, -1980)) == (85.96, 0.76)


def test_equal_frames_after_a_jump_back_are_not_a_repeat_without_another():
    # recorded: the clock goes back to new video, in which two frames are equal
    # to others 6 s before; then it reaches what went out before the jump
    def new(a, b):  # frames 200 and 201 show the same as 50 and 51
        pics = (i - 150 if i in (200, 201) else i for i in range(a, b))
        return b"".join(
            _vf(30 + i / 25, b"new %d" % p)
            for i, p in zip(range(a, b), pics, strict=True)
        )

    t = Timeline()
    old = b"".join(_vf(40 + i / 25, b"old %d" % i) for i in range(100))
    t.feed(PAT + PMT + old)
    out, events = t.feed(new(0, 250) + old + _vf(44, b"on") + _vf(44.04, b"on 2"))
    assert out == new(0, 250) + _vf(44, b"on") + _vf(44.04, b"on 2")
    assert [e for e, _ in events] == ["back", "repeat"]


def test_new_video_behind_the_cut_is_not_a_repeat():
    # going back to frames never sent, then to new pictures at timestamps sent
    def frame(seconds, picture):
        return pes_with_pts(seconds) + packet(VIDEO_PID, picture, False)

    t = Timeline()
    t.feed(PAT + PMT + b"".join(frame(100 + i / 25, b"old %d" % i) for i in range(50)))
    behind = b"".join(frame(99 + i / 25, b"new %d" % i) for i in range(75))
    out, events = t.feed(behind)
    assert out == behind and [e for e, _ in events] == ["back"]


def test_a_stream_without_sync_is_passed_on_once_in_small_reads():
    t = Timeline()
    junk = bytes(b for b in range(256) if b != 0x47) * 3  # sync lost for good
    stream = (PAT + PMT) * 2 + junk[:600]
    out, i = b"", 0
    for n in (760, 150, 1, 1, 1, 1, 1, 7, 13, len(stream)):
        out += t.feed(stream[i : i + n])[0]
        i += n
    assert len(out) <= len(stream) and stream.startswith(out)  # nothing twice


def _ts():
    """Streams as an emitter's could go wrong: real packets with any timestamps,
    in any order, mixed with noise, read in pieces of any size."""
    frame = st.builds(
        pes,
        st.sampled_from([VIDEO_PID, VIDEO_PID + 1, 0x1FFF]),
        st.sampled_from([0xE0, 0xC0, 0xBD]),
        st.floats(0, 95443, allow_nan=False),  # PTS wraps at 2**33 / 90 kHz
        st.one_of(st.none(), st.floats(0, 95443, allow_nan=False)),
    )
    packets = st.one_of(
        st.sampled_from([PAT, PMT, IDR, P_SLICE]), frame, st.binary(max_size=400)
    )
    return st.lists(packets, max_size=80).map(b"".join)


@given(_ts(), st.lists(st.integers(1, 3000), max_size=12), st.booleans())
def test_fuzz_timeline(stream, reads, jump):
    t, out, i = Timeline(), b"", 0
    t0 = time.monotonic()
    for n in [*reads, len(stream)]:
        out += t.feed(stream[i : i + n])[0]
        assert not (t.watch and t.repeat)
        i += n
        if jump and i > len(stream) // 2:
            t.jumped()
            assert t.watch is None and t.repeat is None
            jump = False
    # it only leaves things out (repeats, what comes before a keyframe)
    assert len(out) <= len(stream)
    assert time.monotonic() - t0 < 2.0


def test_a_jump_is_marked_as_a_discontinuity_on_each_pid():
    t, m = Timeline(), Marker()
    before = PAT + PMT + pes_with_pts(100) + P_SLICE
    assert (
        m.feed(t.feed(before)[0], t.take_breaks(), t.pids) == before
    )  # nothing to mark
    t.jumped()
    # the keyframe's packet has an adaptation field (a PCR, say): marked in it
    # counter 5, one byte of flags (random access), then the frame's start
    with_af = bytes([0x47, 0x41, 0x00, 0x35, 1, 0x40]) + IDR[4:186]
    pat = bytearray(PAT)
    pat[3] |= 9
    keyframe = bytes(pat) + PMT + bytes(with_af) + P_SLICE
    out, _ = t.feed(keyframe)
    out = m.feed(out, t.take_breaks(), t.pids)
    # PAT and PMT have none: a packet of only an adaptation field before each
    assert out[:PACKET] == marker(0, 8) and out[PACKET : 2 * PACKET] == bytes(pat)
    assert out[2 * PACKET : 3 * PACKET] == marker(PMT_PID, 15)  # PMT's counter is 0
    video = out[4 * PACKET : 5 * PACKET]
    assert video[5] == 0xC0 and video[:5] == with_af[:5] and video[6:] == with_af[6:]
    assert out[5 * PACKET :] == P_SLICE  # once per PID
    assert len(out) == len(keyframe) + 2 * PACKET


def test_timestamps_jumping_are_marked_and_a_skipped_repeat_is_not():
    t, m = Timeline(), Marker()
    first = PAT + PMT + b"".join(_vf(100 + i / 25, b"f%d" % i) for i in range(50))
    assert m.feed(t.feed(first)[0], t.take_breaks(), t.pids) == first
    repeat = b"".join(_vf(100.8 + i / 25, b"f%d" % (20 + i)) for i in range(30))
    new = b"".join(_vf(102 + i / 25, b"f%d" % (50 + i)) for i in range(5))
    out, events = t.feed(repeat + new)
    assert [e for e, _ in events] == ["repeat"]
    # a byte copy up to where it was cut: the stream goes on as it was
    assert m.feed(out, t.take_breaks(), t.pids) == new
    later = _vf(130, b"later 0") + _vf(130.04, b"later 1")
    out = m.feed(t.feed(later)[0], t.take_breaks(), t.pids)
    assert out == marker(VIDEO_PID, 15) + later  # 28 s ahead: marked


def test_a_repeat_that_stops_short_of_its_cut_is_marked_where_it_ends():
    t, m = Timeline(), Marker()
    first = PAT + PMT + b"".join(_vf(100 + i / 25, b"f%d" % i) for i in range(50))
    m.feed(t.feed(first)[0], t.take_breaks(), t.pids)
    repeat = b"".join(_vf(100.8 + i / 25, b"f%d" % (20 + i)) for i in range(10))
    new = _vf(102, b"new 0") + _vf(102.04, b"new 1")  # the repeat never reached 101.96
    out, events = t.feed(repeat + new)
    assert [e for e, _ in events] == ["repeat"]
    assert m.feed(out, t.take_breaks(), t.pids) == marker(VIDEO_PID, 15) + new


def test_remuxed_repeat_with_shifted_timestamps_is_left_out():
    def frame(pts, picture, cc=0):
        pkt = bytearray(pes_with_pts(pts))
        pkt[3] = (pkt[3] & 0xF0) | (cc & 0xF)
        rest = bytearray(packet(VIDEO_PID, picture, False))
        rest[3] = (rest[3] & 0xF0) | ((cc + 1) & 0xF)
        return bytes(pkt) + bytes(rest)

    # First stretch: frames 0..100 at 100.00..104.00 s (0..99 hashed whole)
    t = Timeline()
    first = b"".join(frame(100 + i / 25, b"pic %d" % i, i) for i in range(101))
    assert t.feed(PAT + PMT + first)[1] == []

    # Remuxed repeat: frames 20..99 re-sent with DTS shifted +1.0 s (starts at
    # 101.80 < 104.00, so behind) and different continuity counters, then new frames
    repeat = b"".join(frame(101 + i / 25, b"pic %d" % i, i + 7) for i in range(20, 100))
    new = b"".join(frame(101 + i / 25, b"pic %d" % i, i + 7) for i in range(100, 106))
    out, events = t.feed(repeat + new)
    assert out == new and events == [("repeat", 3.2)]

    # Remuxed repeat after an unseen prelude that passes the old peak:
    # go back to unseen frames at 95.00..105.36 (passing peak 105.20), then
    # re-send frames 100..105 shifted +5.0 s (110.00..110.20)
    prelude = b"".join(
        frame(95.02 + i / 25, b"pre %d" % i, i) for i in range(260)
    )  # 95.02..105.38
    repeat2 = b"".join(
        frame(106 + i / 25, b"pic %d" % i, i + 3) for i in range(100, 106)
    )
    after = b"".join(
        frame(106 + i / 25, b"after %d" % i, i + 3) for i in range(106, 110)
    )
    out_pre, ev_pre = t.feed(prelude)
    out2, ev2 = t.feed(repeat2 + after)
    assert out_pre == prelude and [e for e, _ in ev_pre] == ["back"]
    assert out2 == after and [e for e, _ in ev2] == ["repeat"]

    # After a negatively shifted remuxed repeat (like a clock reset to 0),
    # landing() accounts for repeat_shift and peak follows the new clock.
    t2 = Timeline()
    t2.feed(
        PAT + PMT + b"".join(frame(600 + i / 25, b"m %d" % i, i) for i in range(150))
    )
    # Re-send frames 50..149 on a clock reset to 0.00..3.96 (shift = -602 s)
    head = b"".join(frame(i / 25, b"m %d" % (50 + i), i + 5) for i in range(20))
    out3, events3 = t2.feed(head)
    assert out3 == b"" and events3 == [("repeat", 3.96)]
    # Still inside the shifted repeat at 2.00..2.76 (expected end is 3.96)
    mid = b"".join(frame(2 + i / 25, b"m %d" % (100 + i), i) for i in range(20))
    assert t2.landing(mid) == pytest.approx((-1.96, 0.76), abs=1e-4)
    # Exit onto new frames at 4.00..4.16: peak must follow the new clock (~4 s),
    # not remain stuck at 605.96 s
    resumed = b"".join(frame(4 + i / 25, b"fresh %d" % i, i) for i in range(5))
    assert t2.feed(resumed)[0] == resumed
    assert t2.peak == round((4 + 4 / 25) * 90000)


def test_the_frame_a_remuxed_repeat_cuts_short_goes_out_once_and_whole():
    whole = lambda i, off=0: (
        pes_with_pts(100 + off + i / 25)
        + packet(VIDEO_PID, b"f%d a" % i, False)
        + packet(VIDEO_PID, b"f%d b" % i, False)
    )
    t = Timeline()
    before = b"".join(whole(i) for i in range(49))
    assert t.feed(PAT + PMT + before)[0] == PAT + PMT + before
    # frame 49 arrives without its end; then 20 on again, 90 s earlier
    copy = [whole(i, -90) for i in range(20, 49)]
    out, events = t.feed(whole(49)[:-PACKET] + b"".join(copy[:9]))
    assert out == b"" and [e for e, _ in events] == ["repeat"]
    goes_on = b"".join(whole(i, -90) for i in range(49, 53))
    assert t.feed(b"".join(copy[9:]) + goes_on) == (goes_on, [])


def test_identical_consecutive_frames_are_not_a_remuxed_repeat():
    def blank(pts):
        return pes_with_pts(pts) + packet(VIDEO_PID, b"black", False)

    t = Timeline()
    t.feed(PAT + PMT + b"".join(blank(100 + i / 25) for i in range(50)))
    # Clock goes back to new stream starting with identical black frames
    new_black = b"".join(blank(50 + i / 25) for i in range(20))
    out, events = t.feed(new_black)
    assert out == new_black and [e for e, _ in events] == ["back"]


def test_ahead_jump_marks_discontinuity_at_video_resume_not_earlier_audio():
    audio = lambda seconds: pes(0x101, 0xC0, seconds)

    t, m = Timeline(), Marker()
    start = PAT + PMT + pes_with_pts(100) + audio(100.0)
    assert m.feed(t.feed(start)[0], t.take_breaks(), t.pids) == start

    # 6 s of continuous audio while video drops out, then video resumes at 106.04 s
    audio_only = b"".join(audio(100.2 + i * 0.2) for i in range(29))
    video_back = pes_with_pts(106.04) + P_SLICE
    out, events = t.feed(audio_only + video_back)
    assert [e for e, _ in events] == ["apart", "ahead"]
    breaks = t.take_breaks()
    saved = list(breaks)
    marked = m.feed(out, breaks, t.pids)
    assert breaks == saved  # Marker.feed does not mutate caller's list
    # Continuous audio before video resumes must pass untouched (no marker on it)
    assert marked.startswith(audio_only)
    assert marked[len(audio_only) :] == marker(VIDEO_PID, 15) + video_back


def test_timeline_memory_is_bounded_when_dts_does_not_advance(monkeypatch):
    from aceclient import timeline as tl_mod

    monkeypatch.setattr(tl_mod, "MAX_FRAMES", 30)
    t = Timeline()
    # distinct PTS + distinct ES payloads, but frozen DTS so self.sent never grows
    frames = b"".join(
        pes_with_pts(100 + i / 25, 100.0) + packet(VIDEO_PID, b"f%d" % i, False)
        for i in range(80)
    )
    t.feed(PAT + PMT + frames)
    assert len(t.es_order) <= 30 and len(t.es_seen) <= 30
    assert len(t.unhashed) <= 30


def test_repeat_started_before_channel_open_marks_discontinuity_on_resume():
    # Recording 8c33a4f3: channel opens at 100..102s, emitter rewinds to 96s
    # (unseen frames, emitted after a "back" break), then reaches 100s (already
    # sent), drops 100..102s, and resumes at 102s. Resuming jumps
    # from 100s to 102s, so Marker must mark the discontinuity on each PID.
    t, m = Timeline(), Marker()
    opened = PAT + PMT + b"".join(_vf(100 + i / 25, b"f%d" % i) for i in range(50))
    assert m.feed(t.feed(opened)[0], t.take_breaks(), t.pids) == opened

    unseen_earlier = b"".join(_vf(96 + i / 25, b"pre %d" % i) for i in range(100))
    repeated = b"".join(_vf(100 + i / 25, b"f%d" % i) for i in range(50))
    resumed = b"".join(_vf(102 + i / 25, b"res %d" % i) for i in range(5))
    out, events = t.feed(unseen_earlier + repeated + resumed)
    assert [e for e, _ in events] == ["back", "repeat"]
    assert t.last_repeats == [(True, 0.0)]
    breaks = t.take_breaks()
    # One break when going back to 96s, and a second when jumping 100s -> 102s
    assert len(breaks) == 2
    marked = m.feed(out, breaks, t.pids)
    # The resumed video starts with a discontinuity marker for VIDEO_PID
    assert marked.endswith(marker(VIDEO_PID, 15) + resumed)


def test_bframe_pts_reordering_without_dts_does_not_trigger_back_or_breaks():
    # A muxer that emits B-frames with PTS only (no DTS): timestamps step back
    # by 40..200 ms every GOP. Must pass through cleanly with no "back" events
    # and no discontinuity breaks.
    t = Timeline()
    pts_order = [10.00, 10.12, 10.04, 10.08, 10.24, 10.16, 10.20, 10.36, 10.28, 10.32]
    stream = PAT + PMT + b"".join(pes_with_pts(p) + P_SLICE for p in pts_order)
    out, events = t.feed(stream)
    assert out == stream
    assert events == []
    assert t.take_breaks() == []
    assert t.watch is None


def test_static_card_repeated_pairs_do_not_trigger_remux_after_back():
    # Static cards repeat distinct I/P frame pairs with forward DTS (measured on
    # real recordings: 2349 distinct pairs in 10 pieces). Once seen twice in
    # normal flow, those ES hashes are marked ambiguous so a subsequent clock
    # reset ("back") never mistakes the static card for a remuxed repeat.
    def frame(pts, picture, cc=0):
        pkt = bytearray(pes_with_pts(pts))
        pkt[3] = (pkt[3] & 0xF0) | (cc & 0xF)
        rest = bytearray(packet(VIDEO_PID, picture, False))
        rest[3] = (rest[3] & 0xF0) | ((cc + 1) & 0xF)
        return bytes(pkt) + bytes(rest)

    card = [b"I-static-card", b"P-static-card-1", b"P-static-card-2"]
    t = Timeline()
    first = b"".join(frame(100 + i / 25, card[i % len(card)], i) for i in range(30))
    assert t.feed(PAT + PMT + first)[1] == []

    # Clock resets back to 0 s while still showing the same static card
    after_back = b"".join(frame(i / 25, card[i % len(card)], i + 5) for i in range(15))
    out, events = t.feed(after_back)
    assert out == after_back
    assert [e for e, _ in events] == ["back"]
    assert t.repeat is None


def test_static_card_to_live_video_still_detects_remux_repeat():
    # Per-hash ambiguity never poisons the channel: once a static card gives way
    # to unique live video, a remuxed repeat of the live video is caught normally
    # (even if a previously-ambiguous black frame sits inside the repeated scene).
    def frame(pts, picture, cc=0):
        pkt = bytearray(pes_with_pts(pts))
        pkt[3] = (pkt[3] & 0xF0) | (cc & 0xF)
        rest = bytearray(packet(VIDEO_PID, picture, False))
        rest[3] = (rest[3] & 0xF0) | ((cc + 1) & 0xF)
        return bytes(pkt) + bytes(rest)

    t = Timeline()
    static = b"".join(
        frame(100 + i / 25, b"card-I" if i % 2 == 0 else b"card-P", i)
        for i in range(20)
    )
    # Live video starting at 100.80 s, with one ambiguous "card-I" frame at i=10
    live_pics = [b"card-I" if i == 10 else b"live %d" % i for i in range(50)]
    live = b"".join(
        frame(100.80 + i / 25, live_pics[i], i) for i in range(len(live_pics))
    )
    assert t.feed(PAT + PMT + static + live)[1] == []

    # Remuxed repeat of live[5:49] with clock shifted -100 s, then fresh frames
    repeat = b"".join(frame(0.80 + i / 25, live_pics[i], i + 3) for i in range(5, 49))
    fresh = b"".join(
        frame(0.80 + i / 25, b"after %d" % i, i + 3) for i in range(50, 55)
    )
    out, events = t.feed(repeat + fresh)
    assert out == fresh
    assert [e for e, _ in events] == ["repeat"]


def test_remux_requires_coherent_clock_shift_between_consecutive_frames():
    # Two distinct consecutive frames matching sent ES in order but with
    # incompatible DTS shifts (different frame pace) are not a remuxed repeat.
    def frame(pts, picture, cc=0):
        pkt = bytearray(pes_with_pts(pts))
        pkt[3] = (pkt[3] & 0xF0) | (cc & 0xF)
        rest = bytearray(packet(VIDEO_PID, picture, False))
        rest[3] = (rest[3] & 0xF0) | ((cc + 1) & 0xF)
        return bytes(pkt) + bytes(rest)

    t = Timeline()
    first = b"".join(frame(100 + i / 25, b"scene %d" % i, i) for i in range(30))
    assert t.feed(PAT + PMT + first)[1] == []

    # Frame 5 at 50.00 (shift = -50.20 s) followed by frame 6 at 50.44
    # (shift = -49.80 s, 400 ms drift > SHIFT_TOL = 125 ms)
    bogus = (
        frame(50.00, b"scene 5", 9)
        + frame(50.44, b"scene 6", 10)
        + frame(50.48, b"other", 11)
    )
    out, events = t.feed(bogus)
    assert out == bogus
    assert [e for e, _ in events] == ["back"]
    assert t.repeat is None


def test_remuxed_repeat_survives_mid_packet_piece_skip():
    # When Swarm skips pieces of a remuxed repeat, the piece before the skip
    # ends mid-frame (held in Timeline.rest) and the landing piece starts
    # mid-packet. Sync loss inside that held frame must not exit the repeat
    # early and leak the rest of the repeat to the viewer.
    def frame(pts, picture, cc=0):
        pkt = bytearray(pes_with_pts(pts))
        pkt[3] = (pkt[3] & 0xF0) | (cc & 0xF)
        rest = bytearray(packet(VIDEO_PID, picture, False))
        rest[3] = (rest[3] & 0xF0) | ((cc + 1) & 0xF)
        return bytes(pkt) + bytes(rest)

    t = Timeline()
    first = b"".join(frame(100 + i / 25, b"p %d" % i, i) for i in range(60))
    assert t.feed(PAT + PMT + first)[1] == []

    # Piece before skip: starts a remux repeat of frames 10..20, cut mid-packet
    # inside frame 20 (leaving a held PES start in t.rest)
    remux_head = b"".join(
        frame(50 + i / 25, b"p %d" % i, i + 5) for i in range(10, 21)
    )[:-50]
    out1, ev1 = t.feed(remux_head)
    assert out1 == b"" and [e for e, _ in ev1] == ["repeat"]

    # Skip pieces holding frames 21..49; landing piece starts mid-packet inside
    # frame 50, continues hashed remux frames 51..58, then delivers fresh frames
    remux_tail = b"".join(
        frame(50 + i / 25, b"p %d" % i, i + 5) for i in range(50, 59)
    )[73:]
    fresh = b"".join(frame(50 + i / 25, b"fresh %d" % i, i + 5) for i in range(59, 64))
    out2, ev2 = t.feed(remux_tail + fresh)
    assert out2 == fresh and ev2 == []


def test_timeline_state_machine_fuzz():
    """Stateful fuzzer over Timeline's NORMAL / WATCHING / SKIPPING transitions:
    mixes live video, static cards, byte-copy repeats, remuxed repeats (direct
    and after unseen preludes), clock resets, jumps, audio drift, and split
    reads while checking state, counter, offset, and Marker invariants."""

    def make_frame(pts, picture, cc=0, keyframe=False):
        pkt = bytearray(pes_with_pts(pts))
        pkt[3] = (pkt[3] & 0xF0) | (cc & 0xF)
        rest = bytearray(IDR if keyframe else packet(VIDEO_PID, picture, False))
        rest[3] = (rest[3] & 0xF0) | ((cc + 1) & 0xF)
        return bytes(pkt) + bytes(rest)

    class TimelineMachine(RuleBasedStateMachine):
        def __init__(self):
            super().__init__()
            self.allow_skip = True
            self.t = Timeline(
                memory=10.0,  # short memory so expiration paths fire often
                gap=2.0,
                skip_ahead=lambda seconds, ends: self.allow_skip,
            )
            self.m = Marker()
            self.pts = 100.0
            self.cc = 0
            self.frame_id = 0
            self.history: list[tuple[float, bytes, bytes]] = []  # (pts, pic, raw)
            self.emitted = 0
            self.prev_fresh = 0
            self.last_break = 0
            self._feed(PAT + PMT, chunk=len(PAT + PMT))

        def _feed(self, data, chunk=None):
            step = chunk or len(data) or 1
            for off in range(0, len(data), step):
                out, _ = self.t.feed(data[off : off + step])
                breaks = self.t.take_breaks()
                for b in breaks:
                    assert self.last_break <= b <= self.t.offset
                    self.last_break = b
                self.m.feed(out, breaks, self.t.pids)
                self.emitted += len(out)

        def _next_live(self, count, step=0.04, keyframe_first=False):
            buf = bytearray()
            for i in range(count):
                self.pts = (self.pts + step) % 90000.0
                self.frame_id += 1
                self.cc = (self.cc + 2) & 0xF
                pic = b"live-%d" % self.frame_id
                raw = make_frame(
                    self.pts, pic, self.cc, keyframe=(keyframe_first and i == 0)
                )
                if keyframe_first and i == 0:
                    buf.extend(PAT + PMT)
                buf.extend(raw)
                self.history.append((self.pts, pic, raw))
            self.history = self.history[-400:]
            return bytes(buf)

        @rule(
            count=st.integers(1, 20),
            chunk=st.sampled_from([None, 188, 300, 1000]),
            with_audio=st.booleans(),
            bframe_jitter=st.booleans(),
        )
        def live_frames(self, count, chunk, with_audio, bframe_jitter):
            buf = bytearray()
            for i in range(count):
                self.pts = (self.pts + 0.04) % 90000.0
                pts = self.pts - (0.08 if bframe_jitter and i % 3 == 2 else 0.0)
                self.frame_id += 1
                self.cc = (self.cc + 2) & 0xF
                pic = b"live-%d" % self.frame_id
                raw = make_frame(pts, pic, self.cc)
                if with_audio:
                    buf.extend(pes(0x101, 0xC0, pts))
                buf.extend(raw)
                self.history.append((pts, pic, raw))
            self.history = self.history[-400:]
            self._feed(bytes(buf), chunk=chunk)

        @rule(count=st.integers(4, 16), chunk=st.sampled_from([None, 500]))
        def static_card(self, count, chunk):
            card = (b"card-I", b"card-P1", b"card-P2")
            buf = bytearray()
            for i in range(count):
                self.pts = (self.pts + 0.04) % 90000.0
                self.cc = (self.cc + 2) & 0xF
                buf.extend(make_frame(self.pts, card[i % len(card)], self.cc))
            self._feed(bytes(buf), chunk=chunk)

        @rule(
            back=st.integers(5, 80),
            length=st.integers(3, 60),
            cut_short=st.booleans(),
            chunk=st.sampled_from([None, 250, 752]),
        )
        @precondition(lambda self: len(self.history) >= 10)
        def byte_copy_repeat(self, back, length, cut_short, chunk):
            n = len(self.history)
            start = max(0, n - back)
            end = min(n, start + length)
            if end <= start:
                return
            piece = b"".join(raw for _, _, raw in self.history[start:end])
            if cut_short and len(piece) > 50:
                piece = piece[:-24]
            self._feed(piece, chunk=chunk)

        @rule(
            back=st.integers(6, 80),
            length=st.integers(4, 50),
            shift=st.sampled_from([-50.0, -10.0, 0.0, 1.0, 5.0]),
            bad_pace=st.booleans(),
            chunk=st.sampled_from([None, 300, 1000]),
        )
        @precondition(lambda self: len(self.history) >= 10)
        def remux_repeat(self, back, length, shift, bad_pace, chunk):
            n = len(self.history)
            start = max(0, n - back)
            end = min(n, start + length)
            if end - start < 3:
                return
            buf = bytearray()
            for j, (orig_pts, pic, _) in enumerate(self.history[start:end]):
                jitter = 0.4 * j if bad_pace else 0.0
                pts = (orig_pts + shift + jitter) % 90000.0
                self.cc = (self.cc + 3) & 0xF
                buf.extend(make_frame(pts, pic, self.cc))
            self._feed(bytes(buf), chunk=chunk)

        @rule(
            jump_back=st.floats(3.0, 40.0),
            count=st.integers(2, 15),
            chunk=st.sampled_from([None, 500]),
        )
        def clock_reset_new_video(self, jump_back, count, chunk):
            self.pts = (self.pts - jump_back) % 90000.0
            self._feed(self._next_live(count), chunk=chunk)

        @rule(jump_ahead=st.floats(3.0, 20.0), audio_only=st.integers(0, 6))
        def ahead_or_video_dropout(self, jump_ahead, audio_only):
            buf = bytearray()
            for i in range(audio_only):
                buf.extend(pes(0x101, 0xC0, (self.pts + 0.2 * (i + 1)) % 90000.0))
            self.pts = (self.pts + jump_ahead) % 90000.0
            buf.extend(self._next_live(2))
            self._feed(bytes(buf))

        @rule(junk_len=st.integers(0, 300), recover_keyframe=st.booleans())
        def swarm_jump(self, junk_len, recover_keyframe):
            self.t.jumped()
            self.pts = (self.pts + 8.0) % 90000.0
            data = b"\x00" * junk_len + self._next_live(
                3, keyframe_first=recover_keyframe
            )
            self._feed(data, chunk=300)

        @rule(allow=st.booleans())
        def toggle_skip_ahead(self, allow):
            self.allow_skip = allow

        @rule()
        @precondition(lambda self: len(self.history) >= 4)
        def probe_landing(self):
            sample = b"".join(raw for _, _, raw in self.history[-4:])
            res = self.t.landing(sample)
            if self.t.repeat is None:
                assert res is None
            elif res is not None:
                past, span = res
                assert isinstance(past, float) and isinstance(span, float)

        @invariant()
        def verify_invariants(self):
            t = self.t
            # Strict 3-state mutual exclusion: NORMAL / WATCHING / SKIPPING
            assert not (t.watch is not None and t.repeat is not None)
            if t.watch is not None:
                assert t.watch.sent_at <= t.sent
                assert t.watch.cut_end <= t.offset
            if t.repeat is not None:
                if t.repeat.shift:
                    assert t.repeat.splice is None
                if t.repeat.splice is not None:
                    assert len(t.repeat.splice) == TAIL
            else:
                assert t.carry == b""
            # Bounded memory and exact es_starts refcount
            assert len(t.es_order) <= MAX_FRAMES and len(t.es_seen) <= MAX_FRAMES
            assert len(t.unhashed) <= MAX_FRAMES
            assert sum(t.es_starts.values()) == len(t.es_order)
            assert all(c > 0 for c in t.es_starts.values())
            assert len(t.out_tail) <= MAX_FRAME
            assert not t.out_tail or t.out_tail_at <= t.offset
            # Output offset and fresh counter monotonicity
            assert t.offset == self.emitted
            assert t.fresh >= self.prev_fresh
            self.prev_fresh = t.fresh

    run_state_machine_as_test(
        TimelineMachine,
        settings=settings(max_examples=60, stateful_step_count=35, deadline=None),
    )


def test_repeat_starting_on_piece_boundary_is_held_not_back():
    # Regression (recording 20261213-144714): if a repeat starts on the very
    # last frame of a piece (its 2nd frame is in the next piece), Timeline must
    # hold that frame instead of emitting a false "back" and leaking it.
    t = Timeline()
    first = b"".join(_vf(100 + i / 25, b"f%d" % i) for i in range(61))
    assert t.feed(PAT + PMT + first)[1] == []

    # Piece N ends with frame 10 of a shifted-clock repeat; piece N+1 has 11..59 + fresh
    piece_n = _vf(50 + 10 / 25, b"f10")
    piece_n1 = b"".join(_vf(50 + i / 25, b"f%d" % i) for i in range(11, 60))
    fresh = b"".join(_vf(50 + i / 25, b"new %d" % i) for i in range(60, 65))
    out1, ev1 = t.feed(piece_n)
    assert out1 == b"" and ev1 == []
    out2, ev2 = t.feed(piece_n1 + fresh)
    assert out2 == fresh and [e for e, _ in ev2] == ["repeat"]
    assert t.last_repeats == [(False, -50.0)]


def test_peak_resets_when_backcut_expires_after_source_change():
    # Regression (recording 20261213-144714): after a large clock reset whose
    # BackCut expires, self.peak must not stay stuck at the old clock and
    # corrupt a later BackCut.
    t = Timeline(memory=2.0)
    t.feed(PAT + PMT + b"".join(_vf(2000 + i / 25, b"old %d" % i) for i in range(50)))
    # Source changes to clock at 100 s and runs past `memory` (3 s > 2 s)
    new_src = b"".join(_vf(100 + i / 25, b"src %d" % i) for i in range(80))
    assert [e for e, _ in t.feed(new_src)[1]] == ["back"]
    assert t.watch is None
    # Another jump back to unseen prelude on the new clock: peak must be ~103 s, not 2002 s
    prelude = b"".join(_vf(98 + i / 25, b"pre %d" % i) for i in range(50))
    assert [e for e, _ in t.feed(prelude)[1]] == ["back"]
    assert t.watch is not None and t.watch.peak_dts < 200 * 90000


def test_forward_shifted_remux_repeat_is_detected():
    # A remuxed repeat whose clock shifted forward by more than the repeat
    # length (so DTS jumps forward > MAX_FRAME_STEP instead of backward).
    t = Timeline()
    first = b"".join(_vf(100 + i / 25, b"f%d" % i) for i in range(61))
    assert t.feed(PAT + PMT + first)[1] == []
    # Repeat frames 10..59 (2.0 s) shifted +5.0 s -> starts at 105.40 (+3.0 s ahead)
    repeat = b"".join(_vf(105 + i / 25, b"f%d" % i) for i in range(10, 60))
    fresh = b"".join(_vf(105 + i / 25, b"new %d" % i) for i in range(60, 65))
    out, events = t.feed(repeat + fresh)
    assert out == fresh and events == [("repeat", 2.0)]
    assert t.last_repeats == [(False, 5.0)]
