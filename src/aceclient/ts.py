"""Where to start a viewer in an MPEG-TS stream: at a video keyframe.

A player that starts mid-GOP decodes nothing until the next keyframe (and logs
"non-existing PPS", "no frame!"): starting there instead shows a picture as soon
as data arrives. The start is the PAT right before the keyframe, so the player
learns the programs (PAT, then PMT) before the frame itself.
"""

PACKET = 188
H264, HEVC, MPEG2 = 0x1B, 0x24, (0x01, 0x02)  # PMT stream types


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
        self.buf = b""
        self.pos = None  # next packet to look at
        self.pmts = set()  # PMT PIDs, from the PAT
        self.video = {}  # video PID -> stream type, from the PMT
        self.programs_seen = False  # a PMT was parsed
        self.last_pat = None  # offset of the latest PAT

    def first_sync(self):
        return sync_offset(self.buf)

    def feed(self, data):
        """Add data; returns where to start, or None until a keyframe shows up.
        A stream with no video starts at its first packet."""
        self.buf += data
        buf = self.buf
        if self.pos is None:
            self.pos = sync_offset(buf)
            if self.pos is None:
                return None
        i = self.pos
        while i + PACKET <= len(buf):
            if buf[i] != 0x47:  # lost sync: find it again
                j = sync_offset(buf, i)
                if j is None:
                    break
                i = j
            pkt = buf[i : i + PACKET]
            pid = (pkt[1] & 0x1F) << 8 | pkt[2]
            if pkt[1] & 0x40:  # a PES or section starts here
                pl, rai = payload(pkt)
                if pid == 0:
                    self.last_pat = i
                    self.read_pat(section(pl))
                elif pid in self.pmts:
                    self.read_pmt(section(pl))
                    if self.programs_seen and not self.video:
                        return self.first_sync()
                elif pid in self.video and self.last_pat is not None:
                    pes = pl[:3] == b"\x00\x00\x01" and 0xE0 <= pl[3] <= 0xEF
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
            if program:  # 0 is the network PID, not a PMT
                self.pmts.add((s[k + 2] & 0x1F) << 8 | s[k + 3])

    def read_pmt(self, s):
        if len(s) < 16 or s[0] != 0x02:
            return
        self.programs_seen = True
        k = 12 + ((s[10] & 0x0F) << 8 | s[11])
        while k + 5 <= len(s) - 4:
            kind, pid = s[k], (s[k + 1] & 0x1F) << 8 | s[k + 2]
            if kind in (H264, HEVC, *MPEG2):
                self.video[pid] = kind
            k += 5 + ((s[k + 3] & 0x0F) << 8 | s[k + 4])


TICKS = 90000  # PTS clock: ticks per second
WRAP = 1 << 33  # PTS is 33 bits
BACK = TICKS  # frames come out of order (B-frames), but never a second back
AHEAD = 5 * TICKS


class Timeline:
    """Follows the video timestamps (PTS) of the stream as it goes out. We pass
    each piece on once and in order, so timestamps going back mean the stream
    itself repeats a stretch (an emitter re-sending what it already sent);
    a jump ahead is a gap in it (or a skip of ours, which is logged anyway)."""

    def __init__(self):
        self.rest = b""
        self.synced = False
        self.pid = None  # the video PID: the first one whose PES has a PTS
        self.last = None

    def feed(self, data):
        """Returns the jumps, in seconds (negative: back), this data makes."""
        buf = self.rest + data
        i = 0
        if not self.synced:
            i = sync_offset(buf)
            if i is None:
                self.rest = buf[-2 * PACKET :]
                return []
            self.synced = True
        jumps = []
        while i + PACKET <= len(buf):
            if buf[i] != 0x47:  # lost sync: find it again
                if (j := sync_offset(buf, i)) is None:
                    break
                i = j
                continue
            pid = (buf[i + 1] & 0x1F) << 8 | buf[i + 2]
            if buf[i + 1] & 0x40 and self.pid in (None, pid):
                pl, _ = payload(buf[i : i + PACKET])
                pes = len(pl) >= 14 and pl[:3] == b"\x00\x00\x01"
                if pes and 0xE0 <= pl[3] <= 0xEF and pl[7] & 0x80:
                    self.pid = pid
                    pts = (
                        (pl[9] >> 1 & 7) << 30
                        | pl[10] << 22
                        | (pl[11] >> 1) << 15
                        | pl[12] << 7
                        | pl[13] >> 1
                    )
                    if self.last is not None:
                        d = (pts - self.last) % WRAP
                        d = d - WRAP if d >= WRAP // 2 else d
                        if d < -BACK or d > AHEAD:
                            jumps.append(d / TICKS)
                    self.last = pts
            i += PACKET
        self.rest = buf[i:]
        return jumps
