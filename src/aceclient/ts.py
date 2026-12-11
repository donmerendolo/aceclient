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
TAIL = 4 * PACKET  # bytes passed on that a repeat which is a copy ends with
WRAP = 1 << 33  # PTS is 33 bits
# bytes of a frame's start that must match for it to be a frame already sent:
# all its first packet holds. The same timestamps alone aren't enough: an
# emitter whose clock starts over reaches them again with new video
SAME = 184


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


class Timeline:
    """Follows the video timestamps of the stream as it goes out.

    Frames go out in the order they are decoded, which isn't the order they are
    shown in (B-frames), so their presentation stamps (PTS) go back a little all
    the time; their decoding stamps (DTS) don't: in every recording they went back
    only at a repeat or a clock starting over. So that is what is followed.

    We pass each piece on once and in order, so timestamps going back come from
    the stream itself. When they go back to frames already sent (an emitter
    re-sending a stretch, typically after its own source stalled: the same PTS
    and the same first SAME bytes), the repeat is left out: `skip_ahead(seconds,
    ends)` is told of it as it starts, and where it ends (see `ends`), and says
    whether the swarm skips the rest of its pieces (see Swarm.skip_repeat), so
    the player gets the stream going on instead of seconds it already showed. If
    not, the repeat passes through: waiting it out would starve the player; and
    if the swarm can't skip it after all, it says so (`pass_on`). Going back to
    timestamps never sent (a new source, its own clock) passes through too.

    A repeat that is a byte copy (every one recorded) ends where the stream was
    cut off: the emitter re-sends from a while back, up to the very byte it had
    stopped at, which can be in the middle of a frame or of a packet, and goes on
    from there. So the last bytes passed on before a repeat are looked for in
    it, and the stream goes on right after them: the frame the repeat cut in two
    goes out whole, with the packet left short, instead of its first part alone.
    If that tail never shows up (a repeat that stops short of the cut, never
    seen), it ends at its first frame not sent before instead: leaving it out
    must end somewhere.

    When the swarm jumps over pieces it couldn't get, it says so (`jumped`): what
    comes next starts mid-frame, its frames referring to ones never received, so
    a player would show broken pictures until the next keyframe. The stream goes
    on from the PAT before that keyframe instead: a short pause, a whole picture.

    Audio timestamps are compared with the video's too: when they drift apart by
    more than `apart` seconds, the stream itself has audio from one moment and
    video from another (after a cut in it, say), and the player shows that.

    The video and audio followed are the first PIDs that carry them. If the video
    moves to another PID (an emitter restarting with another mux) and `pid_switch`
    seconds of it go by there with nothing on ours, that one is followed instead:
    otherwise every new frame would go unseen, and the stream taken for one that
    only repeats itself."""

    def __init__(
        self,
        skip_repeats=True,
        memory=300.0,
        gap=5.0,
        apart=3.0,
        pid_switch=3.0,
        skip_ahead=None,
        jump_wait=1 << 24,
    ):
        self.skip_repeats = skip_repeats  # else only report them
        self.keep = memory * TICKS  # how much of the stream sent is remembered
        self.gap = gap * TICKS  # jumping ahead more: reported
        self.apart = apart * TICKS  # audio this far from the video: reported
        self.jump_wait = jump_wait  # after a jump, bytes looked through for a keyframe
        self.pid_switch = pid_switch * TICKS  # video elsewhere this long: follow it
        self.skip_ahead = skip_ahead or (lambda seconds, ends: True)
        self.elsewhere = {}  # other video PID -> first PTS since ours had a frame
        self.apid = None  # the audio PID followed: the first one with a PTS
        self.av_apart = False  # audio and video are apart right now
        self.rest = b""
        self.synced = False
        self.pid = None  # the video PID: the first one whose PES has a PTS
        self.top = None  # newest DTS of the stretch going out
        self.sent = 0  # ticks of stream sent so far, to know what is old
        # PTS -> (self.sent then, start of that frame, where it went out)
        self.seen = {}
        self.order = collections.deque()  # (self.sent, PTS) as they went out
        self.dropping = None  # PTS where the repeat being left out started
        self.fresh = 0  # frames that went out never sent before (not repeats)
        self.offset = 0  # bytes passed on so far
        self.tail = b""  # the last bytes passed on
        self.splice = None  # while leaving a repeat out: the tail it should reach
        self.carry = b""  # and the end of what was left out, in case it is split
        self.finder = None  # after a jump: looking for a keyframe to go on from

    def feed(self, data):
        """Returns (data to send on, [(event, seconds)]); events are "repeat"
        (left out), "back" (timestamps went back to new frames), "ahead",
        "overshot" (ahead right after a repeat whose pieces were skipped: maybe
        more were skipped than the repeat had) and "apart" / "together" (audio
        vs video)."""
        if self.finder is not None:
            if (start := self.finder.feed(data)) is None:
                if len(self.finder.buf) <= self.jump_wait:
                    return b"", []
                start = self.finder.first_sync() or 0  # no keyframe: go on as is
            data, self.finder = self.finder.buf[start:], None
        buf = self.rest + data
        i, piece = 0, len(self.rest)  # where this piece's data starts in buf
        if not self.synced:
            i = sync_offset(buf)
            if i is None:  # not yet: hold a little, in case a packet starts there
                self.rest = buf[-2 * PACKET :]
                self.offset += max(0, len(buf) - 2 * PACKET)
                return buf[: -2 * PACKET], []
            self.synced = True
        out, kept_from, events = [], i, []
        # where the frame starting now began: right after the last packet of the
        # frame before (its PAT, PMT and audio come before its video starts), so
        # a repeat is cut out whole, and what goes on starts whole
        frame_from = i
        # events and audio state then: the audio of a repeat's first frame comes
        # before its video, and is the repeat's, so not compared with the stream
        mark, apart_then = len(events), self.av_apart
        resume = self.find_end(self.carry + buf, 0, len(self.carry))
        while i + PACKET <= len(buf):
            if resume is not None and i >= resume:  # the repeat reached the tail
                i = kept_from = frame_from = resume
                self.dropping, self.splice, resume = None, None, None
                continue
            # lost sync: find it again; the packet before the break was cut short
            # (an emitter stopping mid-packet, say), so it is left out too
            if buf[i] != 0x47 or (i + PACKET < len(buf) and buf[i + PACKET] != 0x47):
                if (j := sync_offset(buf, i + 1)) is None:
                    break
                if self.dropping is None:
                    out.append(buf[kept_from:i])
                i = kept_from = frame_from = j
                continue
            pid = (buf[i + 1] & 0x1F) << 8 | buf[i + 2]
            cut = frame_from
            if buf[i + 1] & 0x40:  # a PES starts here
                found = pes_start(payload(buf[i : i + PACKET])[0])
                was = self.dropping
                if found and is_video(found[0]) and self.follow(pid, found[1], events):
                    # where buf's bytes go out, if they do: buf[x] at at + x
                    at = self.offset + sum(map(len, out)) - kept_from
                    events += self.frame(
                        *found[1:], at + i, at + max(kept_from, cut), i - piece
                    )
                    if was is None and self.dropping is not None:
                        out.append(buf[kept_from : max(kept_from, cut)])
                        tail = (self.tail + b"".join(out))[-TAIL:]
                        self.splice = tail if len(tail) == TAIL else None
                        resume = self.find_end(buf, max(kept_from, cut))
                        events[mark:-1] = [
                            e for e in events[mark:-1] if e[0] != "apart"
                        ]
                        self.av_apart = apart_then
                    elif was is not None and self.dropping is None:
                        kept_from = cut
                        self.splice, resume = None, None
                elif found and is_audio(found[0]) and self.apid in (None, pid):
                    self.apid = pid
                    events += self.sound(found[1])
            if pid == self.pid:
                frame_from = i + PACKET
                mark, apart_then = len(events), self.av_apart
            i += PACKET
        if self.dropping is None:
            out.append(buf[kept_from:i])
        if i + PACKET <= len(buf):  # sync lost for good: pass the rest on as is
            if self.dropping is None:
                out.append(buf[i : len(buf) - 2 * PACKET])
            i = max(i, len(buf) - 2 * PACKET)
        self.rest = buf[i:]
        if self.dropping is not None and self.splice:
            self.carry = (self.carry + buf[:i])[1 - TAIL :]
        else:
            self.splice, self.carry = None, b""
        sent = b"".join(out)
        self.tail = (self.tail + sent)[-TAIL:]
        self.offset += len(sent)
        return sent, events

    def pass_on(self):
        """The repeat being left out can't be skipped after all (the rest of it
        isn't out yet): leaving it out would starve the player for as long as it
        lasts. What is left of it goes on, from its next keyframe; the stream
        after it is taken as it comes."""
        if self.dropping is not None:
            self.jumped()
            self.top = None

    def jumped(self):
        """The data from now on doesn't follow what came before: pieces between
        were skipped. Goes on at the next keyframe; a repeat being left out ends
        (what comes is past it)."""
        # shortcut: the frame cut by the jump already went out, broken; holding
        # every frame back until the next starts would fix it, if it matters
        self.finder = KeyframeFinder()
        self.rest, self.synced = b"", False
        self.dropping, self.splice, self.carry = None, None, b""

    def find_end(self, buf, start, before=0):
        """Where the repeat being left out reaches the tail passed on before it,
        so the stream goes on: the offset right after it in `buf` (searched from
        `start`) less `before`; None if not there."""
        if self.dropping is None or not self.splice:
            return None
        at = buf.find(self.splice, start)
        return None if at < 0 else at + TAIL - before

    def follow(self, pid, pts, events):
        """Whether this video frame is on the PID followed; moves to its PID if
        only that one has carried video for pid_switch seconds."""
        if self.pid in (None, pid):
            self.pid = pid
            self.elsewhere.clear()
            return True
        first = self.elsewhere.setdefault(pid, pts)
        if ahead(pts, first) < self.pid_switch:
            return False
        # a new mux: its own clock, maybe its own audio PID; a repeat being left
        # out is over (the new frames are not it)
        self.pid, self.apid, self.av_apart = pid, None, False
        self.top, self.dropping = None, None
        self.elsewhere.clear()
        events.append(("pid", pid))
        return True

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

    def frame(self, pts, dts, start, here, end, into):
        """A video frame starting; `here`: where it goes out if it does, `end`:
        where what goes out ends if it is a repeat, `into`: bytes into the piece
        going out its start is."""
        events = []
        if self.dropping is not None:
            if self.was_sent(pts, start):
                return []  # still the repeat
            d = ahead(dts, self.top)
            self.dropping = None
            if d < 0:  # frames never sent, back: a new stretch
                events.append(("back", d / TICKS))
                self.top = dts
            elif d > self.gap:  # past where it was, by more: frames went missing
                # after skipping the repeat's pieces: maybe more than its rest
                events.append(("overshot", d / TICKS))
                self.top = dts
            # else past where the stream was: go on
        elif self.top is not None:
            d = ahead(dts, self.top)
            if d < 0:
                if not self.was_sent(pts, start):
                    events.append(("back", d / TICKS))
                elif self.skip_repeats and self.skip_ahead(
                    -d / TICKS, self.ends(pts, end, into)
                ):
                    self.dropping = pts
                    return [("repeat", -d / TICKS)]
                else:
                    events.append(("repeat shown", -d / TICKS))
                self.top = dts
            elif d > self.gap:
                events.append(("ahead", d / TICKS))
                self.top = dts
        if not self.was_sent(pts, start):
            self.fresh += 1
        self.remember(pts, dts, start, here)
        return events

    def ends(self, pts, end, into):
        """Where in the stream, in bytes from the start of the piece going out, a
        repeat starting with frame `pts` reaches the tail passed on before it.
        It is a byte copy, so it reaches it as far from that frame as the tail
        was from it when it went out. Anything left
        out in between (an earlier repeat) only brings this closer."""
        return into + (end - self.seen[pts][2]) - TAIL

    def was_sent(self, pts, start):
        entry = self.seen.get(pts)
        return entry is not None and entry[1] == start

    def remember(self, pts, dts, start, here):
        if self.top is None:
            self.top = dts
        elif (d := ahead(dts, self.top)) > 0:
            self.sent += d
            self.top = dts
        self.seen[pts] = (self.sent, start, here)
        self.order.append((self.sent, pts))
        while self.order and self.sent - self.order[0][0] > self.keep:
            when, old = self.order.popleft()
            if self.seen.get(old, (None,))[0] == when:
                del self.seen[old]
