"""Where to start a viewer in an MPEG-TS stream: at a video keyframe.

A player that starts mid-GOP decodes nothing until the next keyframe (and logs
"non-existing PPS", "no frame!"): starting there instead shows a picture as soon
as data arrives. The start is the PAT right before the keyframe, so the player
learns the programs (PAT, then PMT) before the frame itself.
"""

import collections
import hashlib
import itertools
import re

PACKET = 188
NULL_PID = 0x1FFF
H264, HEVC, MPEG2 = 0x1B, 0x24, (0x01, 0x02)  # PMT stream types
PUSI = re.compile(rb"[\x40-\x7f\xc0-\xff]")  # TS header byte 1 with PUSI bit set


def sync_offset(buf, start=0):
    """First offset >= start where three packets in a row begin with 0x47."""
    i = start
    while (i := buf.find(b"\x47", i)) >= 0 and i + 2 * PACKET < len(buf):
        if buf[i + PACKET] == buf[i + 2 * PACKET] == 0x47:
            return i
        i += 1
    return None


def payload(pkt):
    """(payload, random_access_indicator) of a TS packet."""
    afc = (pkt[3] >> 4) & 3
    off, rai = 4, False
    if afc & 2:
        length = pkt[4]
        rai = length > 0 and bool(pkt[5] & 0x40)
        off = 5 + length
    return (pkt[off:] if afc & 1 and off < PACKET else b""), rai


def section(pl):
    """A PSI section (PAT, PMT) starting in this payload, or b""."""
    if not pl:
        return b""
    s = pl[1 + pl[0] :]  # skip the pointer field
    return s[: 3 + ((s[1] & 0x0F) << 8 | s[2])] if len(s) >= 3 else b""


def is_keyframe(es, kind):
    """Whether this start of a video PES carries a keyframe (or the sequence
    headers that precede one), judged by the codec's own start codes."""
    j = es.find(b"\x00\x00\x01")
    while 0 <= j < len(es) - 3:
        b = es[j + 3]
        if kind in MPEG2:
            if b == 0xB3:  # sequence header
                return True
        elif not b & 0x80:  # NAL header: forbidden bit is 0
            if kind == H264 and b & 0x1F in (5, 7):  # IDR slice, SPS
                return True
            if kind == HEVC and (b >> 1) & 0x3F in (
                19,
                20,
                21,
                32,
                33,
            ):  # IRAP, VPS, SPS
                return True
        j = es.find(b"\x00\x00\x01", j + 3)
    return False


class KeyframeFinder:
    """Fed the stream as it comes; says where a viewer should start."""

    def __init__(self):
        self.buf = bytearray()
        self.pos = None  # next packet to look at
        self.pmts = set()  # PMT PIDs, from the PAT
        self.pmts_seen = set()  # PMT PIDs parsed so far
        self.video = {}  # video PID -> stream type, from the PMT
        self.last_pat = None  # offset of the latest PAT

    def first_sync(self):
        return sync_offset(self.buf)

    def feed(self, data):
        """Add data; returns where to start, or None until a keyframe shows up.
        A stream with no video starts at its first packet."""
        self.buf.extend(data)
        buf = self.buf
        n = len(buf)
        if self.pos is None:
            self.pos = sync_offset(buf)
            if self.pos is None:
                return None
        i = self.pos
        while i + PACKET <= n:
            if buf[i] != 0x47:  # lost sync: find it again
                j = sync_offset(buf, i)
                if j is None:
                    break
                i = j
            b1 = buf[i + 1]
            if b1 & 0x40:  # a PES or section starts here
                pid = (b1 & 0x1F) << 8 | buf[i + 2]
                pl, rai = payload(buf[i : i + PACKET])
                if pid == 0:
                    self.last_pat = i
                    self.read_pat(section(pl))
                elif pid in self.pmts:
                    if self.read_pmt(section(pl)):
                        self.pmts_seen.add(pid)
                    if self.pmts <= self.pmts_seen and not self.video:
                        return self.first_sync()
                elif pid in self.video and self.last_pat is not None:
                    pes = (
                        len(pl) >= 9
                        and pl[:3] == b"\x00\x00\x01"
                        and 0xE0 <= pl[3] <= 0xEF
                    )
                    if pes and (rai or is_keyframe(pl[9 + pl[8] :], self.video[pid])):
                        return self.last_pat
            i += PACKET
        self.pos = i
        return None

    def read_pat(self, s):
        if len(s) < 12 or s[0] != 0x00:
            return
        for k in range(8, len(s) - 4 - 3, 4):
            program = s[k] << 8 | s[k + 1]
            if program and len(self.pmts) < MAX_PIDS:  # 0 is the network PID, not a PMT
                self.pmts.add((s[k + 2] & 0x1F) << 8 | s[k + 3])

    def read_pmt(self, s):
        if len(s) < 16 or s[0] != 0x02:
            return False
        k = 12 + ((s[10] & 0x0F) << 8 | s[11])
        while k + 5 <= len(s) - 4:
            kind, pid = s[k], (s[k + 1] & 0x1F) << 8 | s[k + 2]
            if kind in (H264, HEVC, *MPEG2) and len(self.video) < MAX_PIDS:
                self.video[pid] = kind
            k += 5 + ((s[k + 3] & 0x0F) << 8 | s[k + 4])
        return True


TICKS = 90000  # PTS clock: ticks per second
WRAP = 1 << 33  # PTS is 33 bits
# bytes of a frame's start that must match for it to be a frame already sent:
# fewer than its first packet holds, as a remuxed copy may split it elsewhere
# (recorded: 157 bytes there with a PCR, 165 without). The same timestamps alone aren't enough: an
# emitter whose clock starts over reaches them again with new video. Nor are
# these bytes: a keyframe starts with headers (SPS, PPS, SEI) that its encoder
# writes the same each time, so the whole frame must match too (see Timeline)
SAME = 128
MAX_PIDS = 256  # PAT/PMT PID tables cap on hostile streams
# largest step between consecutive video frames: anything bigger (or backwards)
# is an internal cut or repeat, not one frame's duration
MAX_FRAME_STEP = TICKS // 2


def ahead(a, b):
    """How far PTS a is past PTS b, across the 33-bit wrap."""
    d = (a - b) % WRAP
    return d - WRAP if d >= WRAP // 2 else d


def is_video(sid):
    return 0xE0 <= sid <= 0xEF


def is_audio(sid):
    return 0xC0 <= sid <= 0xDF or sid == 0xBD  # MPEG audio/AAC; AC-3 and the like


def stamp(b):
    """A 33-bit PTS or DTS from its 5 bytes in a PES header."""
    return (
        (b[0] >> 1 & 7) << 30 | b[1] << 22 | (b[2] >> 1) << 15 | b[3] << 7 | b[4] >> 1
    )


def pes_start(pl):
    """(stream id, PTS, DTS, first SAME bytes of the elementary stream) of a PES
    start that carries a PTS, or None. Without a DTS, it is the PTS."""
    if len(pl) < 14 or pl[:3] != b"\x00\x00\x01" or not pl[7] & 0x80:
        return None
    pts = stamp(pl[9:14])
    dts = stamp(pl[14:19]) if pl[7] & 0x40 and len(pl) >= 19 else pts
    return pl[3], pts, dts, bytes(pl[9 + pl[8] :][:SAME])


def piece_duration(buf):
    """Video duration in one MPEG-TS piece from its video PES DTSs:
    (duration_secs, first_dts, last_dts, frames, jumps), or None if fewer than
    two video frames have a valid consecutive step.

    Adjacent timestamps within +/-0.5 s belong to the same continuous segment
    (small backward steps are B-frame PTS reordering when a muxer omits DTS,
    not cuts). Larger jumps split segments and are replaced with the median
    frame step so a piece with an internal cut still yields its true bitrate."""
    pos = sync_offset(buf)
    if pos is None:
        return None
    dts, vpid, n = [], None, len(buf)
    while pos + PACKET <= n:
        if buf[pos] != 0x47:
            pos = sync_offset(buf, pos)
            if pos is None:
                break
            continue
        b1 = buf[pos + 1]
        if b1 & 0x40:
            pid = (b1 & 0x1F) << 8 | buf[pos + 2]
            if vpid is None or pid == vpid:
                f = pes_start(payload(buf[pos : pos + PACKET])[0])
                if f and is_video(f[0]):
                    vpid = pid
                    dts.append(f[2])
        pos += PACKET
    if len(dts) < 2:
        return None
    segs = [[0]]
    for a, b in itertools.pairwise(dts):
        d = ahead(b, a)
        if -MAX_FRAME_STEP <= d <= MAX_FRAME_STEP:
            segs[-1].append(segs[-1][-1] + d)
        else:
            segs.append([0])
    pos_steps = []
    span_ticks = 0
    for seg in segs:
        uniq = sorted(set(seg))
        if len(uniq) >= 2:
            span_ticks += uniq[-1] - uniq[0]
            pos_steps.extend(b - a for a, b in itertools.pairwise(uniq))
    if not pos_steps:
        return None
    jumps = len(segs) - 1
    med = sorted(pos_steps)[len(pos_steps) // 2]
    dur = (span_ticks + (jumps + 1) * med) / TICKS
    return dur, dts[0], dts[-1], len(dts), jumps


def frame_es_hash(buf, start, end, vpid):
    """SHA-1 of the video elementary stream bytes in a frame spanning buf[start:end].
    Independent of TS/PES headers (PTS, DTS, continuity counters), so it matches
    a repeat even when the emitter re-muxed it with a shifted clock."""
    h = hashlib.sha1()
    pl = payload(buf[start : start + PACKET])[0]
    if len(pl) >= 9:
        h.update(pl[9 + pl[8] :])
    vhi, vlo = vpid >> 8, vpid & 0xFF
    i = start + PACKET
    while i + PACKET <= end:
        if (buf[i + 1] & 0x1F) == vhi and buf[i + 2] == vlo:
            afc = (buf[i + 3] >> 4) & 3
            if afc == 1:
                h.update(buf[i + 4 : i + PACKET])
            elif afc == 3:
                off = 5 + buf[i + 4]
                if off < PACKET:
                    h.update(buf[i + off : i + PACKET])
        i += PACKET
    return h.digest()


def marker(pid, cc):
    """A packet of `pid` with only an adaptation field, saying discontinuity."""
    return bytes([0x47, pid >> 8, pid & 0xFF, 0x20 | cc, 183, 0x80]) + b"\xff" * 182


class Marker:
    """Sets the discontinuity indicator (ISO 13818-1, 2.4.3.4) where the stream
    going out doesn't follow what went before (Timeline.breaks): on the first
    packet of each PID after it, in its adaptation field when it has one with
    flags, else in a packet of only an adaptation field put right before it,
    whose continuity counter leads into that packet's. It says that the jump in
    the continuity counters, the clock and the timestamps is meant: no data was
    lost there.

    PIDs not seen within `packets` packets after a break are left unmarked."""

    def __init__(self, packets=20000):
        self.packets = packets
        self.offset = 0  # bytes fed so far: where Timeline.breaks are counted
        self.breaks = collections.deque()
        self.pending = None  # PIDs to mark still, after a break
        self.at = 0  # where the next packet to look at starts
        self.left = 0  # packets to look at still

    def feed(self, data, breaks, pids):
        self.breaks.extend(breaks)
        base, self.offset = self.offset, self.offset + len(data)
        buf, put = None, []
        while True:
            if (
                self.breaks
                and self.breaks[0] < self.offset
                and (self.pending is None or self.breaks[0] <= self.at)
            ):
                self.at = self.breaks.popleft()
                self.pending = set(pids) - {NULL_PID}
                self.left = self.packets
            if self.pending is None:
                break
            i = self.at - base
            if i + 6 > len(data):
                break  # its header comes with the next data
            # shortcut: a header split between two feeds ends the marking; what
            # Timeline passes on ends on a packet boundary, so it doesn't happen
            if i < 0 or data[i] != 0x47:
                self.pending = None
                continue
            pid = (data[i + 1] & 0x1F) << 8 | data[i + 2]
            if pid in self.pending:
                self.pending.discard(pid)
                buf = buf or bytearray(data)
                flags = data[i + 3]
                if flags & 0x20 and data[i + 4]:  # an adaptation field with flags
                    buf[i + 5] |= 0x80
                else:  # a packet with a payload counts one up from the marker's
                    cc = flags & 0xF
                    put.append((i, marker(pid, (cc - 1) % 16 if flags & 0x10 else cc)))
            self.at += PACKET
            self.left -= 1
            if not self.pending or not self.left:
                self.pending = None
        if buf is None:
            return data
        out, last = [], 0
        for i, extra in put:
            out += [buf[last:i], extra]
            last = i
        out.append(buf[last:])
        return b"".join(out)
