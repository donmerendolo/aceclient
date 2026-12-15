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
    KeyframeFinder,
    Marker,
    is_keyframe,
)


def test_keyframes_are_judged_by_the_codec():
    es = b"\x00\x00\x01\x41"  # H.264 P slice; as HEVC it would read as a VPS
    assert not is_keyframe(es, H264)
    assert is_keyframe(es, HEVC)
    f = KeyframeFinder()
    assert f.feed(PAT + PMT + P_SLICE * 3) is None
    assert f.feed(IDR) is not None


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
