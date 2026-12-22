from hypothesis import given
from hypothesis import strategies as st
from tsdata import (
    IDR,
    P_SLICE,
    PAT,
    PMT,
    VIDEO_PID,
    packet,
    pes,
)

from aceclient.ts import (
    H264,
    HEVC,
    PACKET,
    TICKS,
    WRAP,
    KeyframeFinder,
    Marker,
    is_keyframe,
    payload,
    pes_start,
    piece_duration,
)


def test_keyframes_are_judged_by_the_codec():
    es = b"\x00\x00\x01\x41"  # H.264 P slice; as HEVC it would read as a VPS
    assert not is_keyframe(es, H264)
    assert is_keyframe(es, HEVC)
    f = KeyframeFinder()
    assert f.feed(PAT + PMT + P_SLICE * 3) is None
    assert f.feed(IDR) is not None


def test_a_frame_starts_the_same_however_much_its_first_packet_holds():
    # recorded: a remuxed copy with the PCR in other packets, 157 bytes or 165
    head, es = payload(pes(VIDEO_PID, 0xE0, 1.0))[0][:14], bytes(range(165))
    assert pes_start(head + es)[3] == pes_start(head + es[:157])[3]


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


@given(_ts())
def test_fuzz_keyframe_finder(stream):
    f = KeyframeFinder()
    for i in range(0, len(stream), 500):
        f.feed(stream[i : i + 500])
    f.first_sync()


def test_keyframe_finder_handles_short_pes_payloads():
    short3 = (
        bytes([0x47, 0x41, 0x00, 0x30, 180, 0x00]) + b"\xff" * 179 + b"\x00\x00\x01"
    )
    short6 = (
        bytes([0x47, 0x41, 0x00, 0x30, 177, 0x00])
        + b"\xff" * 176
        + b"\x00\x00\x01\xe0\x00\x00"
    )
    f = KeyframeFinder()
    assert f.feed(PAT + PMT + short3 + short6) is None
    assert f.feed(IDR) is not None


def test_marker_handles_short_trailing_bytes():
    m = Marker()
    assert m.feed(bytes([0x47, 0x01, 0x00, 0x20]), [0], {0x100}) == bytes(
        [0x47, 0x01, 0x00, 0x20]
    )


def test_keyframe_finder_waits_for_all_pmts_in_multiprogram_ts():
    # PAT listing two programs: PMT 0x1000 (audio-only) and PMT 0x1001 (H.264 video)
    pat_sec = (
        bytes([0x00, 0xB0, 17, 0, 1, 0xC1, 0, 0])
        + bytes([0, 1, 0xF0, 0x00, 0, 2, 0xF0, 0x01])
        + bytes(4)
    )
    pat2 = packet(0, b"\x00" + pat_sec)
    audio_pmt_sec = (
        bytes([0x02, 0xB0, 18, 0, 1, 0xC1, 0, 0, 0xE1, 0x01, 0xF0, 0x00])
        + bytes([0x0F, 0xE1, 0x01, 0xF0, 0x00])
        + bytes(4)
    )
    audio_pmt = packet(0x1000, b"\x00" + audio_pmt_sec)
    video_pmt_sec = (
        bytes([0x02, 0xB0, 18, 0, 2, 0xC1, 0, 0, 0xE1, 0x00, 0xF0, 0x00])
        + bytes([H264, 0xE1, 0x00, 0xF0, 0x00])
        + bytes(4)
    )
    video_pmt = packet(0x1001, b"\x00" + video_pmt_sec)
    f = KeyframeFinder()
    # audio-only PMT first: must not give up before seeing the second PMT
    assert f.feed(pat2 + audio_pmt + P_SLICE) is None
    assert f.feed(video_pmt + P_SLICE) is None
    assert f.feed(pat2 + IDR) == 5 * PACKET


def test_piece_duration_measures_video_dts_and_survives_internal_cuts():
    # 25 frames at 25 fps (0.04 s each) = 1.00 s; audio packets ignored
    frames = [pes(VIDEO_PID, 0xE0, 10.0 + k * 0.04) for k in range(25)]
    audio = [pes(VIDEO_PID + 1, 0xC0, 10.0 + k * 0.02) for k in range(10)]
    dur, first, last, count, jumps = piece_duration(b"".join(frames + audio))
    assert abs(dur - 1.0) < 1e-6
    assert first == int(10.0 * TICKS) and last == int(10.96 * TICKS)
    assert count == 25 and jumps == 0

    # internal repeat (-20 s) and forward cut (+50 s): still ~1.00 s, jumps == 2
    cut = (
        [pes(VIDEO_PID, 0xE0, 100.0 + k * 0.04) for k in range(10)]
        + [pes(VIDEO_PID, 0xE0, 80.0 + k * 0.04) for k in range(8)]
        + [pes(VIDEO_PID, 0xE0, 130.0 + k * 0.04) for k in range(7)]
    )
    dur, _, _, count, jumps = piece_duration(b"".join(cut))
    assert abs(dur - 1.0) < 1e-6 and count == 25 and jumps == 2

    # 33-bit PTS/DTS wrap midway through the piece
    wrap_s = WRAP / TICKS
    across = [
        pes(VIDEO_PID, 0xE0, (wrap_s - 0.2 + k * 0.04) % wrap_s) for k in range(10)
    ]
    dur, _, _, count, jumps = piece_duration(b"".join(across))
    assert abs(dur - 0.4) < 1e-3 and count == 10 and jumps == 0

    # B-frame PTS reordering when a muxer omits DTS: small backward steps are
    # reordered frames, not cuts (exact duration, jumps == 0)
    bframe_pts = [
        0.00,
        0.12,
        0.04,
        0.08,
        0.24,
        0.16,
        0.20,
        0.36,
        0.28,
        0.32,
    ]
    bframes = [pes(VIDEO_PID, 0xE0, t) for t in bframe_pts]
    dur, _, _, count, jumps = piece_duration(b"".join(bframes))
    assert abs(dur - 0.40) < 1e-6 and count == 10 and jumps == 0

    # non-TS, audio-only, or single-frame pieces return None
    assert piece_duration(b"not mpeg-ts" * 100) is None
    assert piece_duration(b"".join(audio)) is None
    assert piece_duration(PAT + PMT + frames[0]) is None


@given(_ts())
def test_fuzz_piece_duration(stream):
    res = piece_duration(stream)
    if res is not None:
        dur, _, _, frames, jumps = res
        assert dur > 0 and frames >= 2 and jumps >= 0
