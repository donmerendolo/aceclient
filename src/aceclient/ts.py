"""Where to start a viewer in an MPEG-TS stream: at a video keyframe.

A player that starts mid-GOP decodes nothing until the next keyframe (and logs
"non-existing PPS", "no frame!"): starting there instead shows a picture as soon
as data arrives. The start is the PAT right before the keyframe, so the player
learns the programs (PAT, then PMT) before the frame itself.
"""

import collections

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


def ahead(a, b):
    """How far PTS a is past PTS b, across the 33-bit wrap."""
    d = (a - b) % WRAP
    return d - WRAP if d >= WRAP // 2 else d


def is_video(sid):
    return 0xE0 <= sid <= 0xEF


def is_audio(sid):
    return 0xC0 <= sid <= 0xDF or sid == 0xBD  # MPEG audio/AAC; AC-3 and the like


def pes_start(pl, same):
    """(stream id, PTS, first `same` bytes of the elementary stream) of a PES
    start that carries a PTS, or None."""
    if len(pl) < 14 or pl[:3] != b"\x00\x00\x01" or not pl[7] & 0x80:
        return None
    pts = (
        (pl[9] >> 1 & 7) << 30
        | pl[10] << 22
        | (pl[11] >> 1) << 15
        | pl[12] << 7
        | pl[13] >> 1
    )
    return pl[3], pts, bytes(pl[9 + pl[8] :][:same])


class Timeline:
    """Follows the video timestamps (PTS) of the stream as it goes out.

    We pass each piece on once and in order, so timestamps going back come from
    the stream itself. When the frames there are ones it already sent (an emitter
    re-sending a stretch, typically after its own source stalled), the repeat is
    left out until the stream gets past where it was: the player sees a pause,
    which a cushion hides, instead of seconds it already showed. Timestamps going
    back to frames never seen (a new source, its own clock) pass through.

    Audio timestamps are compared with the video's too: when they drift apart by
    more than `apart` seconds, the stream itself has audio from one moment and
    video from another (after a cut in it, say), and the player shows that."""

    def __init__(
        self, skip_repeats=True, memory=120.0, same=32, back=1.0, gap=5.0, apart=3.0
    ):
        self.skip_repeats = skip_repeats  # else only report them
        self.keep = memory * TICKS  # how far back frames are remembered
        self.same = same  # bytes of a frame's start that must match for a repeat
        self.back = back * TICKS  # going back less: frames out of order (B-frames)
        self.gap = gap * TICKS  # jumping ahead more: reported
        self.apart = apart * TICKS  # audio this far from the video: reported
        self.apid = None  # the audio PID followed: the first one with a PTS
        self.av_apart = False  # audio and video are apart right now
        self.rest = b""
        self.synced = False
        self.pid = None  # the video PID: the first one whose PES has a PTS
        self.top = None  # newest PTS that went out
        self.seen = {}  # PTS -> start of that frame, for the last `keep` ticks
        self.order = collections.deque()  # PTS in self.seen, oldest first
        self.dropping = None  # PTS where the repeat being left out started

    def feed(self, data):
        """Returns (data to send on, [(event, seconds)]); events are "repeat"
        (left out), "back" (timestamps went back to new frames), "ahead", and
        "apart" / "together" (audio vs video)."""
        buf = self.rest + data
        i = 0
        if not self.synced:
            i = sync_offset(buf)
            if i is None:  # not yet: hold a little, in case a packet starts there
                self.rest = buf[-2 * PACKET :]
                return buf[: -2 * PACKET], []
            self.synced = True
        out, kept_from, events = [], i, []
        while i + PACKET <= len(buf):
            if buf[i] != 0x47:  # lost sync: find it again
                if (j := sync_offset(buf, i)) is None:
                    break
                if self.dropping is None:
                    out.append(buf[kept_from:i])
                i = kept_from = j
                continue
            pid = (buf[i + 1] & 0x1F) << 8 | buf[i + 2]
            known = self.pid is not None and self.apid is not None
            if buf[i + 1] & 0x40 and (not known or pid in (self.pid, self.apid)):
                found = pes_start(payload(buf[i : i + PACKET])[0], self.same)
                if found and is_video(found[0]) and self.pid in (None, pid):
                    self.pid = pid
                    was = self.dropping
                    events += self.frame(*found[1:])
                    if was is None and self.dropping is not None:
                        out.append(buf[kept_from:i])
                    elif was is not None and self.dropping is None:
                        kept_from = i
                elif found and is_audio(found[0]) and self.apid in (None, pid):
                    self.apid = pid
                    events += self.sound(found[1])
            i += PACKET
        if self.dropping is None:
            out.append(buf[kept_from:i])
        if i + PACKET <= len(buf):  # sync lost for good: pass the rest on as is
            if self.dropping is None:
                out.append(buf[i : len(buf) - 2 * PACKET])
            i = max(i, len(buf) - 2 * PACKET)
        self.rest = buf[i:]
        return b"".join(out), events

    def sound(self, pts):
        if self.dropping is not None or self.top is None:
            return []
        off = ahead(pts, self.top)
        if not self.av_apart and abs(off) > self.apart:
            self.av_apart = True
            return [("apart", off / TICKS)]
        if self.av_apart and abs(off) <= self.apart / 2:
            self.av_apart = False
            return [("together", off / TICKS)]
        return []

    def frame(self, pts, start):
        events = []
        if self.dropping is not None:
            d = ahead(pts, self.top)
            if d > -self.back and self.seen.get(pts) != start:
                # past where the stream was, or frames it never sent but just
                # around there (B-frames go out before the frames they follow)
                self.dropping = None
            elif self.seen.get(pts) == start:
                return []  # still the repeat
            else:  # frames we never sent, well back: a new timeline after all
                self.dropping = None
                events.append(("back", d / TICKS))
                self.forget()
        if self.top is not None:
            d = ahead(pts, self.top)
            if d < -self.back:
                if len(start) >= 8 and self.seen.get(pts) == start:
                    if self.skip_repeats:
                        self.dropping = pts
                        return [("repeat", -d / TICKS)]
                    events.append(("repeat", -d / TICKS))
                else:
                    events.append(("back", d / TICKS))
                self.forget()
            elif d > self.gap:
                events.append(("ahead", d / TICKS))
                self.forget()
        if self.top is None or ahead(pts, self.top) > 0:
            self.top = pts
        self.seen[pts] = start
        self.order.append(pts)
        while self.order and ahead(self.top, self.order[0]) > self.keep:
            self.seen.pop(self.order.popleft(), None)
        return events

    def forget(self):
        """A new timeline: what came before can't be repeated in this one."""
        self.seen.clear()
        self.order.clear()
        self.top = None
