"""MPEG-TS packets to feed the code that reads the stream."""

from aceclient.ts import H264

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


def pes(pid, sid, seconds):
    """A PES start with a PTS: video (sid 0xE0) or audio (0xC0)."""
    pts = int(seconds * 90000)
    stamp = [
        0x21 | (pts >> 29 & 0x0E),
        pts >> 22 & 0xFF,
        pts >> 14 & 0xFE | 1,
        pts >> 7 & 0xFF,
        pts << 1 & 0xFE | 1,
    ]
    return packet(pid, bytes([0, 0, 1, sid, 0, 0, 0x80, 0x80, 5, *stamp]))


def pes_with_pts(seconds):
    return pes(VIDEO_PID, 0xE0, seconds)
