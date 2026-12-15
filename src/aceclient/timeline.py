"""Following an MPEG-TS stream's timeline: repeat detection, cuts, and A/V sync."""

import collections
import hashlib

from .ts import (
    MAX_FRAME_STEP,
    PACKET,
    PUSI,
    TICKS,
    WRAP,
    KeyframeFinder,
    ahead,
    frame_es_hash,
    is_audio,
    is_video,
    payload,
    pes_start,
    sync_offset,
)

TAIL = 4 * PACKET  # bytes passed on that a repeat which is a copy ends with
# a frame bigger than this isn't kept to tell a repeat by (it passes through)
MAX_FRAME = 4 << 20
# hard cap on remembered frames even if DTS never advances (60 s at 60 fps = 3600)
MAX_FRAMES = 10_000
AV_EVENTS = ("apart", "together")  # from the audio: a repeat's say nothing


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
    not (it hasn't started), the repeat passes through. Going back to
    timestamps never sent (a new source, its own clock) passes through too.

    The first frame of a repeat must be the same as the one sent, byte for byte,
    from its first packet to the next frame's: its timestamps and first bytes
    alone can be those of new video (an encoder that starts over twice, its
    keyframe's headers the same each time). For a byte-copy repeat this holds
    on the TS packets as sent, so that frame is held back until it has all come.
    Some emitters instead remux the repeat with a shifted PTS/DTS clock (or
    after resetting their clock to 0), keeping the coded video elementary stream
    identical byte for byte: those are detected by hashing the video elementary
    stream of each frame and requiring two distinct consecutive frames to match
    in order.

    A repeat can also start before the first frame we sent (a viewer who joined
    during the stretch the emitter re-sends): the timestamps go back to frames
    never sent, which pass through, and then reach frames that were. While the
    stream is still behind the newest frame sent, the first frame that is one
    sent, whole and byte for byte, starts the repeat there, as if the stream had
    gone back to it; where and how the stream was cut is kept from when it went
    back, so the repeat ends at that cut as any other.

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

    The video and audio followed are the first PIDs that carry them."""

    def __init__(
        self,
        skip_repeats=True,
        memory=60.0,
        gap=5.0,
        apart=3.0,
        skip_ahead=None,
        jump_wait=1 << 24,
    ):
        self.skip_repeats = skip_repeats  # else only report them
        self.keep = memory * TICKS  # how much of the stream sent is remembered
        self.gap = gap * TICKS  # jumping ahead more: reported
        self.apart = apart * TICKS  # audio this far from the video: reported
        self.jump_wait = jump_wait  # after a jump, bytes looked through for a keyframe
        self.skip_ahead = skip_ahead or (lambda seconds, ends: True)
        self.apid = None  # the audio PID followed: the first one with a PTS
        self.av_apart = False  # audio and video are apart right now
        self.rest = b""
        self.synced = False
        self.pid = None  # the video PID: the first one whose PES has a PTS
        self.top = None  # newest DTS of the stretch going out
        self.peak = None  # newest DTS sent at all
        # after going back to frames never sent, while still behind `peak`: where
        # what went out ended then and its last bytes (see frame); None otherwise
        self.cut = None
        self.cut_tail = None  # the tail to end a repeat found behind the cut at
        # kept across peak advances after a backward jump, for remuxed repeats
        # whose unseen prelude passes the old peak before reaching sent frames
        self.last_back = None
        self.sent = 0  # ticks of stream sent so far, to know what is old
        # PTS -> (self.sent then, start of that frame, where it went out)
        self.seen = {}
        self.order = collections.deque()  # (self.sent, PTS) as they went out
        # video ES sha1 -> (self.sent, pts, dts, here, seq), for remuxed repeats
        self.es_seen = {}
        self.es_order = collections.deque()  # (self.sent, es_sha1, start)
        self.es_starts = collections.Counter()  # start bytes -> active count in es_seen
        self.seq = 0
        self.dropping = None  # PTS where the repeat being left out started
        self.dropped = None  # DTS of the last frame of it left out
        self.remux_dropping = False  # dropping a remuxed repeat (shifted clock)
        self.repeat_shift = 0  # DTS offset (ticks) of a remuxed repeat
        self.fresh = 0  # frames that went out never sent before (not repeats)
        self.offset = 0  # bytes passed on so far
        self.tail = b""  # the last bytes passed on
        self.splice = None  # while leaving a repeat out: the tail it should reach
        self.splice_break = False  # resuming after cut_tail jumps forward past the cut
        self.carry = b""  # and the end of what was left out, in case it is split
        self.finder = None  # after a jump: looking for a keyframe to go on from
        self.whole = {}  # PTS -> sha1 of that frame as it went out, start to end
        self.unhashed = collections.deque()  # (where, PTS, DTS, start, seq)
        self.out_tail = bytearray()  # what went out since the first of them
        self.out_tail_at = 0  # where that starts
        self.pids = set()  # every PID seen: the ones a break is marked on
        # where what goes out doesn't follow what went before (bytes passed on
        # so far then), for Marker: a jump, a repeat ended short of its cut, the
        # stream's own timestamps jumping
        self.breaks = []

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
            data, self.finder = bytes(self.finder.buf[start:]), None
        buf = self.rest + data if self.rest else data
        n = len(buf)
        i, piece = 0, len(self.rest)  # where this piece's data starts in buf
        if not self.synced:
            i = sync_offset(buf)
            if i is None:  # not yet: hold a little, in case a packet starts there
                self.rest = buf[-2 * PACKET :]
                self.offset += max(0, n - 2 * PACKET)
                return buf[: -2 * PACKET], []
            self.synced = True
        out, out_len, kept_from, events, hold = [], 0, i, [], None
        # where the frame starting now began: right after the last packet of the
        # frame before (its PAT, PMT and audio come before its video starts), so
        # a repeat is cut out whole, and what goes on starts whole
        frame_from = i
        # events and audio state then: the audio of a repeat's first frame comes
        # before its video, and is the repeat's, so not compared with the stream
        mark, apart_then = 0, self.av_apart
        resume = (
            self.find_end(self.carry + buf, 0, len(self.carry))
            if self.dropping is not None and self.splice
            else None
        )
        pids_add = self.pids.add
        last_pid = -1
        vpid = self.pid

        def on_pusi(pos, nxt, pid):
            nonlocal vpid, hold, kept_from, out_len, resume
            cut = frame_from
            found = pes_start(payload(buf[pos:nxt])[0])
            was = self.dropping
            if found and is_video(found[0]) and vpid in (None, pid):
                self.pid = vpid = pid
                whole = self.whole_frame(found, buf, pos)
                if whole is None:  # maybe a repeat: wait for all of its frame
                    hold = frame_from
                    return
                # where buf's bytes go out, if they do: buf[x] at at + x
                base = cut if was is not None else kept_from
                at = self.offset + out_len - base
                events.extend(
                    self.frame(
                        *found[1:],
                        at + pos,
                        at + max(base, cut),
                        pos - piece,
                        whole,
                    )
                )
                if self.cut is not None and self.cut[1] is None:  # just went back
                    before = self.tail + b"".join(out) + buf[kept_from:cut]
                    self.cut = (self.cut[0], before[-TAIL:])
                if was is None and self.dropping is not None:
                    chunk = buf[kept_from : max(kept_from, cut)]
                    out.append(chunk)
                    out_len += len(chunk)
                    if self.remux_dropping:
                        self.splice, self.splice_break, resume = None, False, None
                    else:
                        self.splice_break = self.cut_tail is not None
                        tail = self.cut_tail or (self.tail + b"".join(out))[-TAIL:]
                        self.splice = tail if len(tail) == TAIL else None
                        resume = self.find_end(buf, max(kept_from, cut))
                    self.cut_tail = None
                    events[mark:-1] = [
                        e for e in events[mark:-1] if e[0] not in AV_EVENTS
                    ]
                    self.av_apart = apart_then
                elif was is not None and self.dropping is None:
                    kept_from = cut  # what goes out next doesn't follow
                    self.breaks.append(self.offset + out_len)
                    self.splice, self.splice_break, resume = None, False, None
            elif found and is_audio(found[0]) and self.apid in (None, pid):
                self.apid = pid
                events.extend(self.sound(found[1]))

        # Fast path: cleanly synced buffer while not dropping a repeat. Scan sync
        # bytes and PUSI flags at C speed instead of iterating every 188 B packet
        # in Python; fall through to the packet loop if a repeat starts or sync
        # is broken.
        if self.dropping is None and i + PACKET <= n:
            syncs = buf[i:n:PACKET]
            if syncs.count(0x47) == len(syncs):
                end = i + ((n - i) // PACKET) * PACKET
                b1s = buf[i + 1 : end : PACKET]
                b2s = buf[i + 2 : end : PACKET]
                prev_k, done_k = 0, len(b1s)
                for m in PUSI.finditer(b1s):
                    k = m.start()
                    if vpid is not None:
                        vhi, vlo = vpid >> 8, vpid & 0xFF
                        for j in range(k - 1, prev_k - 1, -1):
                            if (b1s[j] & 0x1F) == vhi and b2s[j] == vlo:
                                frame_from = i + (j + 1) * PACKET
                                mark, apart_then = len(events), self.av_apart
                                break
                    pos = i + k * PACKET
                    nxt = pos + PACKET
                    pid = (b1s[k] & 0x1F) << 8 | b2s[k]
                    on_pusi(pos, nxt, pid)
                    if hold is not None:
                        done_k = k + 1
                        break
                    if pid == vpid:
                        frame_from = nxt
                        mark, apart_then = len(events), self.av_apart
                    prev_k = k + 1
                    if self.dropping is not None:
                        done_k = k + 1
                        i = nxt
                        break
                else:
                    i = end
                self.pids.update(
                    (a & 0x1F) << 8 | b
                    for a, b in set(zip(b1s[:done_k], b2s[:done_k], strict=True))
                )

        while hold is None and (nxt := i + PACKET) <= n:
            if resume is not None and i >= resume:  # the repeat reached the tail
                i = kept_from = frame_from = resume
                if self.splice_break:
                    self.breaks.append(self.offset + out_len)
                self.dropping, self.splice, self.splice_break, resume = (
                    None,
                    None,
                    False,
                    None,
                )
                continue
            # lost sync: find it again; the packet before the break was cut short
            # (an emitter stopping mid-packet, say), so it is left out too
            if buf[i] != 0x47 or (nxt < n and buf[nxt] != 0x47):
                if (j := sync_offset(buf, i + 1)) is None:
                    break
                if self.dropping is None:
                    chunk = buf[kept_from:i]
                    out.append(chunk)
                    out_len += len(chunk)
                i = kept_from = frame_from = j
                continue
            b1 = buf[i + 1]
            pid = (b1 & 0x1F) << 8 | buf[i + 2]
            if pid != last_pid:
                last_pid = pid
                pids_add(pid)
            if b1 & 0x40:  # a PES starts here
                on_pusi(i, nxt, pid)
                if hold is not None:
                    break
            if pid == vpid:
                frame_from = nxt
                mark, apart_then = len(events), self.av_apart
            i = nxt
        if hold is not None:  # what is held goes through again with more data
            i = hold
        if self.dropping is None:
            out.append(buf[kept_from:i])
        # sync lost for good: pass the rest on as is
        if hold is None and i + PACKET <= n:
            # all but the last two packets' worth, held back in case sync is found
            # there; none of it when that is all there is (sent once, not again)
            end = max(i, n - 2 * PACKET)
            if self.dropping is None:
                out.append(buf[i:end])
            i = end
        self.rest = buf[i:]
        if self.dropping is not None and self.splice:
            if i >= TAIL - 1:
                self.carry = buf[i - (TAIL - 1) : i]
            elif i:
                self.carry = (self.carry + buf[:i])[1 - TAIL :]
        else:
            self.splice, self.carry = None, b""
        sent = out[0] if len(out) == 1 else b"".join(out)
        if len(sent) >= TAIL:
            self.tail = sent[-TAIL:]
        elif sent:
            self.tail = (self.tail + sent)[-TAIL:]
        self.hash_frames(sent)
        self.offset += len(sent)
        return sent, events

    def take_breaks(self):
        """Return and clear the break offsets recorded since the last call."""
        breaks = self.breaks
        self.breaks = []
        return breaks

    def jumped(self):
        """The data from now on doesn't follow what came before: pieces between
        were skipped. Goes on at the next keyframe; a repeat being left out ends
        (what comes is past it)."""
        # shortcut: the frame cut by the jump already went out, broken; holding
        # every frame back until the next starts would fix it, if it matters
        self.finder = KeyframeFinder()
        self.breaks.append(self.offset)
        self.rest, self.synced = b"", False
        self.dropping, self.splice, self.splice_break, self.carry = (
            None,
            None,
            False,
            b"",
        )
        self.remux_dropping, self.repeat_shift = False, 0
        self.cut = self.last_back = None
        self.unhashed.clear()  # what went out before doesn't go on into what comes
        self.out_tail.clear()

    def landing(self, data):
        """Before the piece a skipped repeat landed on goes out: None if the stream
        goes on in it as expected (the tail passed on before the repeat is there)
        or it can't be told; else (seconds its video is past where the stream was
        cut, seconds of video it holds): past it, the copy ended in a piece
        before; behind it (< 0), the copy is still going on (see Swarm.landed).
        Only an estimate: a repeat that started before the first frame sent went
        out in two stretches, so where its end is can't be told in bytes."""
        if self.dropping is None:
            return None
        tail = self.splice
        if tail:
            if tail in data or any(
                data.startswith(tail[-k:]) for k in range(PACKET, TAIL)
            ):
                return None
        elif not self.remux_dropping:
            return None
        dts, i = [], sync_offset(data)
        while i is not None and i + PACKET <= len(data):
            if data[i] != 0x47:
                i = sync_offset(data, i + 1)
                continue
            pid = (data[i + 1] & 0x1F) << 8 | data[i + 2]
            if pid == self.pid and data[i + 1] & 0x40:
                found = pes_start(payload(data[i : i + PACKET])[0])
                if found and is_video(found[0]):
                    dts.append(found[2])
            i += PACKET
        if not dts:
            return None
        expected = (self.top + self.repeat_shift) % WRAP
        return ahead(dts[0], expected) / TICKS, ahead(dts[-1], dts[0]) / TICKS

    def find_end(self, buf, start, before=0):
        """Where the repeat being left out reaches the tail passed on before it,
        so the stream goes on: the offset right after it in `buf` (searched from
        `start`) less `before`; None if not there."""
        if self.dropping is None or not self.splice:
            return None
        at = buf.find(self.splice, start)
        return None if at < 0 else at + TAIL - before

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

    def frame(self, pts, dts, start, here, end, into, whole=False):
        """A video frame starting; `here`: where it goes out if it does, `end`:
        where what goes out ends if it is a repeat, `into`: bytes into the piece
        going out its start is, `whole`: True for an exact byte-copy repeat,
        ("remux", orig_pts, orig_dts, orig_here) for a remuxed repeat with a
        shifted clock, ("remux_cont", ...) while still inside one (see whole_frame)."""
        events = []
        if self.dropping is not None:
            if self.remux_dropping:
                if isinstance(whole, tuple) and whole[0] == "remux_cont":
                    _, _orig_pts, orig_dts, orig_here = whole
                    again = ahead(dts, self.dropped) < -self.gap
                    self.dropped = dts
                    if again:
                        self.repeat_shift = ahead(dts, orig_dts)
                        back = ahead(self.top, orig_dts)
                        if back > 0 and self.skip_ahead(
                            back / TICKS, into + max(0, end - orig_here)
                        ):
                            return [("repeat", back / TICKS)]
                    return []
                expected = (self.top + self.repeat_shift) % WRAP
                d = ahead(dts, expected)
                shifted = bool(self.repeat_shift)
                self.dropping = None
                self.remux_dropping, self.repeat_shift = False, 0
                self.top = dts
                if shifted:
                    self.peak, self.cut, self.last_back = dts, None, None
                if d < -self.gap:
                    events.append(("back", d / TICKS))
                elif d > self.gap:
                    events.append(("overshot", d / TICKS))
            elif self.was_sent(pts, start):  # still the repeat
                again = ahead(dts, self.dropped) < -self.gap
                self.dropped = dts
                if again and self.skip_ahead(  # back again: another copy, skipped too
                    ahead(self.top, dts) / TICKS, self.ends(pts, end, into)
                ):
                    return [("repeat", ahead(self.top, dts) / TICKS)]
                return []
            else:
                d = ahead(dts, self.top)
                self.dropping = None  # it never reached its cut: see feed
                if d < -MAX_FRAME_STEP:  # frames never sent, back: a new stretch
                    events.append(("back", d / TICKS))
                    self.top = dts
                elif d > self.gap:  # past where it was, by more: frames went missing
                    # after skipping the repeat's pieces: maybe more than its rest
                    events.append(("overshot", d / TICKS))
                    self.top = dts
                # else past where the stream was (or B-frame reordering): go on
        elif self.top is not None:
            d = ahead(dts, self.top)
            if isinstance(whole, tuple) and whole[0] == "remux":
                _, orig_pts, orig_dts, orig_here = whole
                if self.cut is not None and ahead(self.peak, orig_dts) > 0:
                    cut_dts, cut_end = self.peak, self.cut[0]
                    self.cut = self.last_back = None
                elif (
                    self.last_back is not None
                    and ahead(self.last_back[0], orig_dts) > 0
                    and orig_here < self.last_back[1]
                ):
                    cut_dts, cut_end, _ = self.last_back
                    self.last_back = None
                else:
                    cut_dts, cut_end = self.top, end
                back = ahead(cut_dts, orig_dts)
                shift = ahead(dts, orig_dts)
                if (
                    back > 0
                    and self.skip_repeats
                    and self.skip_ahead(
                        back / TICKS, into + max(0, cut_end - orig_here)
                    )
                ):
                    self.dropping, self.dropped = orig_pts, dts
                    self.top, self.repeat_shift = cut_dts, shift
                    self.remux_dropping = True
                    self.cut_tail = None
                    return [("repeat", back / TICKS)]
                if back > 0:
                    events.append(("repeat shown", back / TICKS))
                    self.breaks.append(end)
                self.top = dts
            elif d >= 0 and self.cut and whole is True and self.was_sent(pts, start):
                # behind the cut still, a frame sent: the repeat started before it
                back = ahead(self.peak, dts)
                (cut_end, self.cut_tail), self.cut = self.cut, None
                self.last_back = None
                if self.skip_repeats and self.skip_ahead(
                    back / TICKS, self.ends(pts, cut_end, into)
                ):
                    self.dropping, self.dropped, self.top = pts, dts, self.peak
                    self.remux_dropping, self.repeat_shift = False, 0
                    return [("repeat", back / TICKS)]
                self.cut_tail = None
                events.append(("repeat shown", back / TICKS))
            elif d < 0:
                if not (self.was_sent(pts, start) and whole is True):
                    # small backward steps without a matching frame are B-frame
                    # PTS reordering when a muxer omits DTS, not a clock reset
                    if d < -MAX_FRAME_STEP:
                        events.append(("back", d / TICKS))
                        self.breaks.append(end)
                        if self.cut is None:  # where the stream was cut: see feed
                            self.cut = (end, None)
                            self.last_back = (self.peak, end, self.sent)
                        self.top = dts
                elif self.skip_repeats and self.skip_ahead(
                    -d / TICKS, self.ends(pts, end, into)
                ):
                    self.dropping, self.dropped = pts, dts
                    self.remux_dropping, self.repeat_shift = False, 0
                    return [("repeat", -d / TICKS)]
                else:
                    events.append(("repeat shown", -d / TICKS))
                    self.breaks.append(end)
                    self.top = dts
            elif d > self.gap:
                events.append(("ahead", d / TICKS))
                # mark where video resumes, not at `end`: audio between frames
                # may have been continuous across a video-only dropout
                self.breaks.append(here)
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
        if self.peak is None or ahead(dts, self.peak) > 0:
            self.peak, self.cut = dts, None  # past where it was: nothing behind
        self.seq += 1
        self.seen[pts] = (self.sent, start, here)
        self.whole.pop(pts, None)  # this one is hashed once it has all gone out
        self.unhashed.append((here, pts, dts, start, self.seq))
        while len(self.unhashed) > MAX_FRAMES:
            self.unhashed.popleft()
        self.order.append((self.sent, pts))
        while self.order and (
            self.sent - self.order[0][0] > self.keep or len(self.order) > MAX_FRAMES
        ):
            when, old = self.order.popleft()
            if self.seen.get(old, (None,))[0] == when:
                del self.seen[old]
                self.whole.pop(old, None)
        while self.es_order and (
            self.sent - self.es_order[0][0] > self.keep
            or len(self.es_order) > MAX_FRAMES
        ):
            when, old_h, old_start = self.es_order.popleft()
            if self.es_seen.get(old_h, (None,))[0] == when:
                del self.es_seen[old_h]
            self.es_starts[old_start] -= 1
            if self.es_starts[old_start] <= 0:
                del self.es_starts[old_start]
        if self.last_back is not None and self.sent - self.last_back[2] > self.keep:
            self.last_back = None

    def next_frame(self, buf, i):
        """Offset of the next video PES after buf[i], None if not in buf yet,
        or -1 if sync was lost or the frame exceeds MAX_FRAME."""
        n = len(buf)
        vhi, vlo = self.pid >> 8, self.pid & 0xFF
        j = i + PACKET
        while j + PACKET <= n and j - i <= MAX_FRAME:
            if buf[j] != 0x47:
                return -1  # sync lost inside it: not what went out
            b1 = buf[j + 1]
            if (b1 & 0x40) and (b1 & 0x1F) == vhi and buf[j + 2] == vlo:
                nxt = pes_start(payload(buf[j : j + PACKET])[0])
                if nxt and is_video(nxt[0]):
                    return j
            j += PACKET
        return None if j - i <= MAX_FRAME else -1

    def whole_frame(self, found, buf, i):
        """For a video frame starting at buf[i]: True if it is an exact byte-copy
        repeat, ("remux", orig_pts, orig_dts, orig_here) if two consecutive
        frames match sent video elementary streams (a remuxed repeat with a
        shifted clock), ("remux_cont", ...) while still inside a remuxed repeat,
        None if more data is needed, or False otherwise."""
        _, pts, dts, start = found
        if self.dropping is not None:
            if not self.remux_dropping or not self.es_starts.get(start):
                return False
            j = self.next_frame(buf, i)
            if j is None:
                return None
            if j < 0:
                return False
            hit = self.es_seen.get(frame_es_hash(buf, i, j, self.pid))
            return ("remux_cont", hit[1], hit[2], hit[3]) if hit else False
        behind = ahead(dts, self.top) < 0 if self.top is not None else False
        if self.cut is not None and ahead(dts, self.peak) <= 0:
            behind = True  # still behind the cut, after going back: see frame
        byte_copy = behind and self.was_sent(pts, start) and pts in self.whole
        # remuxed repeat (shifted PTS, identical video ES): also handle clock
        # shifts that happen to land on an already-seen PTS of a different frame
        remux_cand = (behind or self.last_back is not None) and bool(
            self.es_starts.get(start)
        )
        if not byte_copy and not remux_cand:
            return False
        j = self.next_frame(buf, i)
        if j is None:
            return None if byte_copy else False
        if j < 0:
            return False
        if byte_copy and hashlib.sha1(buf[i:j]).digest() == self.whole[pts]:
            return True
        if remux_cand:
            eh1 = frame_es_hash(buf, i, j, self.pid)
            hit1 = self.es_seen.get(eh1)
            if hit1 is not None:
                # require two distinct consecutive frames to match in order, so
                # identical blank/static frames are never mistaken for a repeat
                k = self.next_frame(buf, j)
                if k and k > 0:
                    eh2 = frame_es_hash(buf, j, k, self.pid)
                    hit2 = self.es_seen.get(eh2)
                    if eh2 != eh1 and hit2 is not None and hit2[4] == hit1[4] + 1:
                        return ("remux", hit1[1], hit1[2], hit1[3])
        return False

    def hash_frames(self, sent):
        """Hash the frames that went out whole by now, each from its start to the
        next one's, as they went out: what a repeat of them must be."""
        if not self.unhashed:
            self.out_tail.clear()
            self.out_tail_at = self.offset + len(sent)
            return
        self.out_tail.extend(sent)
        with memoryview(self.out_tail) as mv:
            n_mv = len(mv)
            while len(self.unhashed) >= 2:
                (a, pts, dts, start, seq), (b, *_) = self.unhashed[0], self.unhashed[1]
                entry = self.seen.get(pts)
                if entry and entry[2] == a and a >= self.out_tail_at:
                    s0, s1 = a - self.out_tail_at, min(b - self.out_tail_at, n_mv)
                    if s0 < s1:
                        with mv[s0:s1] as frame:
                            self.whole[pts] = hashlib.sha1(frame).digest()
                        if self.pid is not None:
                            eh = frame_es_hash(mv, s0, s1, self.pid)
                            self.es_seen[eh] = (entry[0], pts, dts, a, seq)
                            self.es_order.append((entry[0], eh, start))
                            self.es_starts[start] += 1
                self.unhashed.popleft()
        a = self.unhashed[0][0]
        if a - self.out_tail_at > 0:
            del self.out_tail[: a - self.out_tail_at]
            self.out_tail_at = a
        if len(self.out_tail) > MAX_FRAME:  # too big to keep: not told by
            self.unhashed.popleft()
            self.out_tail.clear()
            self.out_tail_at = self.offset + len(sent)
