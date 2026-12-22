"""Following an MPEG-TS stream's timeline: repeat detection, cuts, and A/V sync."""

import collections
import dataclasses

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
# max DTS shift drift between two consecutive frames of a remuxed repeat (~125 ms)
SHIFT_TOL = MAX_FRAME_STEP // 4
AV_EVENTS = ("apart", "together")  # from the audio: a repeat's say nothing


@dataclasses.dataclass
class BackCut:
    """State after a backward jump to unseen frames (new source or prelude)."""

    peak_dts: int  # newest DTS sent before going back
    cut_end: int  # output byte offset where the stream stopped before the jump
    sent_at: int  # self.sent when the jump happened (expires after keep)


@dataclasses.dataclass
class Repeat:
    """State while skipping a confirmed repeat."""

    start_pts: int  # original PTS where the repeat started
    start_dts: int  # its first DTS: nothing of it comes before
    last_dts: int  # last discarded DTS (detects back-to-back second copy)
    cut_dts: int  # original DTS where the repeat should end
    shift: int = 0  # 0 for same clock (byte copy); ahead(dts, orig_dts) when shifted
    splice: bytes | None = None  # last TAIL bytes to splice on (when shift == 0)
    from_prelude: bool = False  # True if entered from BackCut (A -> C jump)
    until: int | None = None  # where the keyframe to go on from first went out


class Timeline:
    """Follows the video timestamps of the stream as it goes out.

    Frames go out in the order they are decoded, which isn't the order they are
    shown in (B-frames), so their presentation stamps (PTS) go back a little all
    the time; their decoding stamps (DTS) don't: in every recording they went back
    only at a repeat or a clock starting over. So that is what is followed.

    We pass each piece on once and in order, so timestamps going back come from
    the stream itself. When they jump to frames already sent (an emitter
    re-sending a stretch, typically after its own source stalled), the repeat is
    left out: `skip_ahead(seconds, ends)` is told of it as it starts, and where
    it ends, and says whether the swarm skips the rest of its pieces (see
    Swarm.skip_repeat), so the player gets the stream going on instead of
    seconds it already showed. If not (it hasn't started), the repeat passes
    through. Going back to timestamps never sent (a new source, its own clock)
    passes through too.

    Every repeat — whether a byte-for-byte copy of the TS packets or remuxed
    with a shifted PTS/DTS clock — carries the same coded video elementary
    stream. Each frame's video elementary stream is hashed once it goes out
    whole, and a repeat is detected when two distinct, non-ambiguous consecutive
    frames match remembered ones in order with a coherent clock shift. Because
    static cards emit identical ES frame pairs naturally with forward DTS
    (measured on real recordings), detection is gated on a DTS discontinuity
    (backward or > MAX_FRAME_STEP forward) or an active `BackCut`; a
    hypothetical emitter repeating old video with strictly monotonic DTS and no
    prior discontinuity is intentionally not guessed at.

    A repeat can also start before the first frame we sent (a viewer who joined
    during the stretch the emitter re-sends): the timestamps go back to frames
    never sent, which pass through, and then reach frames that were. While
    `BackCut` is active, the first matching pair of frames sent before that cut
    starts the repeat there. It ends at the last keyframe before that cut, not at
    the cut: the player has just decoded the frames never sent, so what follows
    the cut would refer to frames it no longer has (17 to 24 broken pictures in
    recordings). Up to a keyframe interval is shown twice instead.

    When a repeat keeps the same clock (`shift == 0`, a byte copy, as most
    recorded ones are), it ends where the stream was cut off: the emitter
    re-sends from a while back, up to the very byte it had stopped at, which can
    be in the middle of a frame or of a packet, and goes on from there. So the
    last bytes passed on before the repeat are looked for in it, and the stream
    goes on right after them: the frame the repeat cut in two goes out whole,
    with the packet left short, instead of its first part alone. If that tail
    never shows up (a shifted-clock remux, or a repeat that stops short of the
    cut), it ends at its first frame not sent before instead, marking a
    discontinuity there.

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
        # mutually exclusive state: NORMAL (both None), WATCHING (watch set),
        # or SKIPPING (repeat set)
        self.watch: BackCut | None = None
        self.repeat: Repeat | None = None
        # (from_prelude, shift_secs) for each "repeat" / "repeat shown" event
        # emitted by the latest feed() call, for logging
        self.last_repeats: list[tuple[bool, float]] = []
        self.sent = 0  # ticks of stream sent so far, to know what is old
        # video ES sha1 -> (self.sent, pts, dts, here, seq, key), or (self.sent, None)
        # once that hash repeats in normal flow (ambiguous: static cards/fades)
        self.es_seen = {}
        self.es_order = collections.deque()  # (self.sent, es_sha1, start)
        self.es_starts = collections.Counter()  # start bytes -> active count in es_seen
        self.seq = 0
        self.fresh = 0  # frames that went out never sent before (not repeats)
        self.shown_until = None  # DTS end of a shown (unskipped) repeat
        self.offset = 0  # bytes passed on so far
        self.tail = b""  # the last bytes passed on
        self.carry = b""  # end of what was left out, in case splice is split
        self.finder = None  # after a jump: looking for a keyframe to go on from
        self.unhashed = collections.deque()  # (where, sent, PTS, DTS, start, seq)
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
        self.last_repeats = []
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
        was_apart = self.av_apart
        # where the frame starting now began: right after the last packet of the
        # frame before (its PAT, PMT and audio come before its video starts), so
        # a repeat is cut out whole, and what goes on starts whole
        frame_from = i
        # events and audio state then: the audio of a repeat's first frame comes
        # before its video, and is the repeat's, so not compared with the stream
        mark, apart_then = 0, self.av_apart
        resume = (
            self.find_end(self.carry + buf, 0, len(self.carry))
            if self.repeat is not None and self.repeat.splice
            else None
        )
        pids_add = self.pids.add
        last_pid = -1
        vpid = self.pid

        def on_pusi(pos, nxt, pid):
            nonlocal vpid, hold, kept_from, out_len, resume
            cut = frame_from
            found = pes_start(payload(buf[pos:nxt])[0])
            was = self.repeat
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
                if was is None and self.repeat is not None:
                    stop = max(kept_from, cut)
                    if self.repeat.shift and not self.repeat.from_prelude:
                        # the last frame, maybe cut short, comes whole again where
                        # the stream goes on: sent twice, the second one shifts
                        # what the frames after it refer to (0.6 s of broken
                        # picture in a recording). Not if it went out already,
                        # with an earlier piece
                        last = self.unhashed[-1][0] if self.unhashed else -1
                        if (last := last - self.offset - out_len) >= 0:
                            stop = min(stop, kept_from + last)
                    chunk = buf[kept_from:stop]
                    out.append(chunk)
                    out_len += len(chunk)
                    if not self.repeat.shift and not self.repeat.from_prelude:
                        tail = (self.tail + b"".join(out))[-TAIL:]
                        self.repeat.splice = tail if len(tail) == TAIL else None
                    resume = self.find_end(buf, max(kept_from, cut))
                    events[mark:-1] = [
                        e for e in events[mark:-1] if e[0] not in AV_EVENTS
                    ]
                    self.av_apart = apart_then
                elif was is not None and self.repeat is None:
                    kept_from = cut  # what goes out next doesn't follow
                    self.breaks.append(self.offset + out_len)
                    resume = None
            elif found and is_audio(found[0]) and self.apid in (None, pid):
                self.apid = pid
                events.extend(self.sound(found[1]))

        # Fast path: cleanly synced buffer while not dropping a repeat. Scan sync
        # bytes and PUSI flags at C speed instead of iterating every 188 B packet
        # in Python; fall through to the packet loop if a repeat starts or sync
        # is broken.
        if self.repeat is None and i + PACKET <= n:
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
                    if self.repeat is not None:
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
                self.repeat, resume = None, None
                continue
            # lost sync: find it again; the packet before the break was cut short
            # (an emitter stopping mid-packet, say), so it is left out too
            if buf[i] != 0x47 or (nxt < n and buf[nxt] != 0x47):
                if (j := sync_offset(buf, i + 1)) is None:
                    break
                if self.repeat is None:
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
        if self.repeat is None:
            out.append(buf[kept_from:i])
        # sync lost for good: pass the rest on as is
        if hold is None and i + PACKET <= n:
            # all but the last two packets' worth, held back in case sync is found
            # there; none of it when that is all there is (sent once, not again)
            end = max(i, n - 2 * PACKET)
            if self.repeat is None:
                out.append(buf[i:end])
            i = end
        self.rest = buf[i:]
        if self.repeat is not None and self.repeat.splice:
            if i >= TAIL - 1:
                self.carry = buf[i - (TAIL - 1) : i]
            elif i:
                self.carry = (self.carry + buf[:i])[1 - TAIL :]
        else:
            self.carry = b""
        sent = out[0] if len(out) == 1 else b"".join(out)
        if len(sent) >= TAIL:
            self.tail = sent[-TAIL:]
        elif sent:
            self.tail = (self.tail + sent)[-TAIL:]
        self.hash_frames(sent)
        self.offset += len(sent)
        # apart and together again within one piece (the emitter's gap, its audio
        # first): only what is still so at its end is news
        av = [e for e in events if e[0] in AV_EVENTS]
        if len(av) > 1:
            last = av[-1:] if self.av_apart != was_apart else []
            events = [e for e in events if e[0] not in AV_EVENTS] + last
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
        self.repeat, self.watch, self.shown_until, self.carry = None, None, None, b""
        self.unhashed.clear()  # what went out before doesn't go on into what comes
        self.out_tail.clear()
        self.out_tail_at = self.offset

    def landing(self, data):
        """Before the piece a skipped repeat landed on goes out: None if the stream
        goes on in it as expected (the tail passed on before the repeat is there)
        or it can't be told; else (seconds its video is past where the stream was
        cut, seconds of video it holds): past it, the copy ended in a piece
        before; behind it (< 0), the copy is still going on (see Swarm.landed).
        Video from before the copy started isn't the copy: the emitter's clock
        started over, so the copy ended before this piece too (recorded: 220 s
        to 7 s right after a repeat of 20 s, its new video taken for the copy).
        Only an estimate: a repeat that started before the first frame sent went
        out in two stretches, so where its end is can't be told in bytes."""
        if self.repeat is None:
            return None
        tail = self.repeat.splice
        if tail and (
            tail in data or any(data.startswith(tail[-k:]) for k in range(PACKET, TAIL))
        ):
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
        expected = (self.repeat.cut_dts + self.repeat.shift) % WRAP
        off = ahead(dts[0], expected)
        if ahead(dts[0], self.repeat.start_dts) < -self.gap:
            off = abs(off)
        return off / TICKS, ahead(dts[-1], dts[0]) / TICKS

    def find_end(self, buf, start, before=0):
        """Where the repeat being left out reaches the tail passed on before it,
        so the stream goes on: the offset right after it in `buf` (searched from
        `start`) less `before`; None if not there. The tail of a frame padded with
        filler is in the filler of others too: it isn't the end if the next frame
        to start after it is one already sent."""
        if self.repeat is None or not self.repeat.splice:
            return None
        sent = None
        while (at := buf.find(self.repeat.splice, start)) >= 0:
            end = at + TAIL
            i = sync_offset(buf, end)
            j = self.next_frame(buf, i - PACKET) if i is not None else None
            if j is None or j < 0:
                return end - before  # can't be told
            if sent is None:
                sent = {hit[1:3] for hit in self.es_seen.values()}
                sent.update(u[2:4] for u in self.unhashed)
            if pes_start(payload(buf[j : j + PACKET])[0])[1:3] not in sent:
                return end - before
            start = j
        return None

    def sound(self, pts):
        if self.repeat is not None or self.top is None:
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
        going out its start is, `whole`: ("repeat", orig_pts, orig_dts, orig_here)
        for a confirmed repeat, ("repeat_cont", ...) while still inside one (see
        whole_frame)."""
        events = []
        if self.repeat is not None:
            rep = self.repeat
            cont = isinstance(whole, tuple) and whole[0] == "repeat_cont"
            if cont and not (rep.until and whole[3] and whole[3] >= rep.until):
                _, _orig_pts, orig_dts, orig_here = whole
                again = ahead(dts, rep.last_dts) < -self.gap
                rep.last_dts = dts
                if again and orig_dts is not None and orig_here is not None:
                    rep.start_dts = dts
                    rep.shift = ahead(dts, orig_dts)
                    if rep.shift:
                        rep.splice = None
                    back = ahead(rep.cut_dts, orig_dts)
                    ends = into + max(
                        0, end - orig_here - (TAIL if rep.shift == 0 else 0)
                    )
                    if back > 0 and self.skip_ahead(back / TICKS, ends):
                        self.last_repeats.append((False, rep.shift / TICKS))
                        return [("repeat", back / TICKS)]
                return []
            expected = (rep.cut_dts + rep.shift) % WRAP
            d = ahead(dts, expected)
            self.repeat = None
            # non-splice exit: a truncated frame before the repeat doesn't
            # continue into what comes next (nor should it be hashed twice)
            self.unhashed.clear()
            self.out_tail.clear()
            self.out_tail_at = self.offset
            if rep.shift:
                self.top = self.peak = dts
                self.watch = None
                if d < -self.gap:
                    events.append(("back", d / TICKS))
                elif d > self.gap:
                    events.append(("overshot", d / TICKS))
            else:
                if d < -MAX_FRAME_STEP:  # frames never sent, back: a new stretch
                    events.append(("back", d / TICKS))
                    self.top = dts
                elif d > self.gap:  # past where it was, by more: frames went missing
                    events.append(("overshot", d / TICKS))
                    self.top = dts
                # else past where the stream was (or B-frame reordering): go on
        elif self.top is not None:
            d = ahead(dts, self.top)
            if isinstance(whole, tuple) and whole[0] == "repeat":
                _, orig_pts, orig_dts, orig_here = whole
                until = None
                if (
                    self.watch is not None
                    and ahead(self.watch.peak_dts, orig_dts) > 0
                    and orig_here < self.watch.cut_end
                ):
                    cut_dts, cut_end = self.watch.peak_dts, self.watch.cut_end
                    from_prelude = True
                    # no keyframe marked as such: on after the cut, broken for a bit
                    if key := self.last_key(cut_end):
                        cut_dts, until = key
                        cut_end = until
                else:
                    cut_dts, cut_end, from_prelude = self.top, end, False
                back = ahead(cut_dts, orig_dts)
                shift = ahead(dts, orig_dts)
                ends = into + max(0, cut_end - orig_here - (TAIL if shift == 0 else 0))
                if (
                    back > 0
                    and self.skip_repeats
                    and self.skip_ahead(back / TICKS, ends)
                ):
                    self.watch = None
                    self.shown_until = None
                    self.top = cut_dts
                    self.repeat = Repeat(
                        orig_pts,
                        dts,
                        dts,
                        cut_dts,
                        shift=shift,
                        from_prelude=from_prelude,
                        until=until,
                    )
                    self.last_repeats.append((from_prelude, shift / TICKS))
                    return [("repeat", back / TICKS)]
                if from_prelude:
                    self.watch = None
                if back > 0:
                    self.last_repeats.append((from_prelude, shift / TICKS))
                    events.append(("repeat shown", back / TICKS))
                    self.breaks.append(end)
                    self.shown_until = (cut_dts + shift) % WRAP
                self.top = dts
            elif d < -MAX_FRAME_STEP:
                # small backward steps without a matching frame are B-frame
                # PTS reordering when a muxer omits DTS, not a clock reset
                events.append(("back", d / TICKS))
                self.breaks.append(end)
                if self.watch is None:
                    self.watch = BackCut(self.top, end, self.sent)
                elif ahead(self.peak, self.watch.peak_dts) > 0:
                    self.watch = BackCut(self.peak, end, self.sent)
                self.top = dts
            elif d > self.gap:
                if d > WRAP // 4 and dts < self.top:  # a clock starting over
                    events.append(("back", (dts - self.top) / TICKS))
                else:
                    events.append(("ahead", d / TICKS))
                # mark where video resumes, not at `end`: audio between frames
                # may have been continuous across a video-only dropout
                self.breaks.append(here)
                self.top = dts
        if self.shown_until is not None and ahead(dts, self.shown_until) > 0:
            self.shown_until = None
        if self.shown_until is None and not (
            isinstance(whole, tuple) and whole[0] == "repeat"
        ):
            self.fresh += 1
        self.remember(pts, dts, start, here)
        return events

    def last_key(self, before):
        """(DTS, where it went out) of the last keyframe sent before that offset,
        or None. Told by the random access indicator, set on every keyframe of
        the recordings checked."""
        keys = [
            (hit[3], hit[2])
            for hit in self.es_seen.values()
            if hit[1] is not None and hit[5] and hit[3] < before
        ]
        return max(keys)[::-1] if keys else None

    def _expire_es(self):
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

    def remember(self, pts, dts, start, here):
        if self.top is None:
            self.top = dts
        elif (d := ahead(dts, self.top)) > 0:
            self.sent += d
            self.top = dts
        if self.peak is None or ahead(dts, self.peak) > 0:
            self.peak = dts
        self.seq += 1
        self.unhashed.append((here, self.sent, pts, dts, start, self.seq))
        while len(self.unhashed) > MAX_FRAMES:
            self.unhashed.popleft()
        self._expire_es()
        if self.watch is not None and self.sent - self.watch.sent_at > self.keep:
            self.watch = None
            self.peak = self.top

    def next_frame(self, buf, i):
        """Offset of the next video PES after buf[i], None if not in buf yet,
        -1 if sync was lost inside the frame, or -2 if it exceeds MAX_FRAME."""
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
        return None if j - i <= MAX_FRAME else -2

    def whole_frame(self, found, buf, i):
        """For a video frame starting at buf[i]: ("repeat", orig_pts, orig_dts,
        orig_here) if two consecutive non-ambiguous frames match sent video
        elementary streams with a coherent clock shift, ("repeat_cont", ...)
        while still inside one, None if more data is needed, or False."""
        _, pts, dts, start = found
        if self.repeat is not None:
            # A frame cut mid-frame right before a byte-copy repeat is still in
            # unhashed (not yet in es_seen): stay inside the repeat so feed()
            # reaches TAIL and splices the frame back whole.
            if self.repeat.shift == 0 and any(
                u_pts == pts and u_start == start
                for _, _, u_pts, _, u_start, _ in self.unhashed
            ):
                return ("repeat_cont", pts, dts, None)
            if not self.es_starts.get(start):
                return False
            j = self.next_frame(buf, i)
            if j is None:
                return None
            if j == -1:
                # sync lost inside a held frame (e.g. Swarm skipped the pieces
                # of the repeat): drop this truncated frame and let feed() resync
                # onto the landing piece instead of exiting the repeat early
                return ("repeat_cont", None, None, None)
            if j < 0:
                return False
            hit = self.es_seen.get(frame_es_hash(buf, i, j, self.pid))
            if hit is None:
                return False
            if hit[1] is not None:
                return ("repeat_cont", hit[1], hit[2], hit[3])
            # ambiguous frame (e.g. a fade-to-black inside a repeated scene):
            # stay inside the repeat only while still before its expected end
            expected = (self.repeat.cut_dts + self.repeat.shift) % WRAP
            return (
                ("repeat_cont", None, None, None) if ahead(dts, expected) < 0 else False
            )
        d = ahead(dts, self.top) if self.top is not None else 0
        discont = self.top is not None and (d < 0 or d > MAX_FRAME_STEP)
        if not ((discont or self.watch is not None) and self.es_starts.get(start)):
            return False
        j = self.next_frame(buf, i)
        if j is None:
            return None if discont else False
        if j < 0:
            return False
        eh1 = frame_es_hash(buf, i, j, self.pid)
        hit1 = self.es_seen.get(eh1)
        if hit1 is None or hit1[1] is None:
            return False
        # no jump here: only the stretch before the jump back can be reached. What
        # went out since may just look the same (recorded: two frames equal to
        # those 6 s before, in new video)
        if not discont and hit1[3] >= self.watch.cut_end:
            return False
        # require two distinct, non-ambiguous consecutive frames to match
        # in order with a coherent clock shift
        k = self.next_frame(buf, j)
        if k is None:
            return None if discont else False
        if k < 0:
            return False
        eh2 = frame_es_hash(buf, j, k, self.pid)
        hit2 = self.es_seen.get(eh2)
        if (
            eh2 != eh1
            and hit2 is not None
            and hit2[1] is not None
            and hit2[4] == hit1[4] + 1
        ):
            nxt = pes_start(payload(buf[j : j + PACKET])[0])
            if nxt is not None:
                shift1 = ahead(dts, hit1[2])
                shift2 = ahead(nxt[2], hit2[2])
                if abs(ahead(shift2 % WRAP, shift1 % WRAP)) <= SHIFT_TOL:
                    return ("repeat", hit1[1], hit1[2], hit1[3])
        return False

    def hash_frames(self, sent):
        """Hash the video elementary stream of each frame that went out whole."""
        if not self.unhashed:
            self.out_tail.clear()
            self.out_tail_at = self.offset + len(sent)
            return
        self.out_tail.extend(sent)
        with memoryview(self.out_tail) as mv:
            n_mv = len(mv)
            while len(self.unhashed) >= 2:
                (a, when, pts, dts, start, seq), (b, *_) = (
                    self.unhashed[0],
                    self.unhashed[1],
                )
                if a >= self.out_tail_at:
                    s0, s1 = a - self.out_tail_at, min(b - self.out_tail_at, n_mv)
                    if s0 < s1 and self.pid is not None:
                        eh = frame_es_hash(mv, s0, s1, self.pid)
                        key = payload(bytes(mv[s0 : s0 + PACKET]))[1]
                        self.es_seen[eh] = (
                            (when, None)
                            if eh in self.es_seen
                            else (when, pts, dts, a, seq, key)
                        )
                        self.es_order.append((when, eh, start))
                        self.es_starts[start] += 1
                self.unhashed.popleft()
        self._expire_es()
        a = self.unhashed[0][0]
        if a - self.out_tail_at > 0:
            del self.out_tail[: a - self.out_tail_at]
            self.out_tail_at = a
        if len(self.out_tail) > MAX_FRAME:  # too big to keep: not told by
            self.unhashed.popleft()
            self.out_tail.clear()
            self.out_tail_at = self.offset + len(sent)
