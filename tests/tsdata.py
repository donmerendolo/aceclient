"""MPEG-TS packets to feed the code that reads the stream."""

from aceclient.ts import H264

PMT_PID, VIDEO_PID = 0x1000, 0x100


def packet(pid, payload, pusi=True):
    head = bytes([0x47, (0x40 if pusi else 0) | pid >> 8, pid & 0xFF, 0x10])
    if pid == VIDEO_PID and len(payload) < 184:  # a whole NAL never ends in 0xFFs
        payload = payload.ljust(183, b"\xff") + b"\x80"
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


def stamp(seconds, prefix):
    t = int(seconds * 90000)
    return [
        prefix | (t >> 29 & 0x0E),
        t >> 22 & 0xFF,
        t >> 14 & 0xFE | 1,
        t >> 7 & 0xFF,
        t << 1 & 0xFE | 1,
    ]


def pes(pid, sid, seconds, dts=None):
    """A PES start with a PTS (and a DTS, if given): video (sid 0xE0) or audio
    (0xC0)."""
    if dts is None:
        head = [0x80, 0x80, 5, *stamp(seconds, 0x21)]
    else:
        head = [0x80, 0xC0, 10, *stamp(seconds, 0x31), *stamp(dts, 0x11)]
    return packet(pid, bytes([0, 0, 1, sid, 0, 0, *head]))


def pes_with_pts(seconds, dts=None):
    return pes(VIDEO_PID, 0xE0, seconds, dts)
