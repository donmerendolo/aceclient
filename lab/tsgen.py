"""A test MPEG-TS stream that never repeats, and a byte-for-byte check of what
came out of aceclient against it.

Packet n is a function of n alone, so nothing is stored: the stream is served at
its bitrate to the emitter (`serve`), and `check` finds where aceclient's output
starts in it and compares every byte from there. Each frame (25 a second) is 13
packets: PAT, PMT, an audio PES start, a video PES start (a keyframe once a
second) and 9 more packets of that frame, which carry their own position
(frame, slot) so the check knows where it is.

    python tsgen.py serve PORT [PROFILE]    # the stream, over HTTP, at BITRATE;
                                            # with a PROFILE (repeats.json), in
                                            # bursts and with repeats, as it says
    python tsgen.py check FILE [MIN_BYTES]  # compare a file aceclient wrote; exit
                                            # 1 unless all of it matched, in one
                                            # piece, and at least MIN_BYTES
    python tsgen.py bitrate                 # BITRATE, for the emitter
"""

import hashlib
import http.server
import json
import socketserver
import struct
import sys
import time

PACKET, SLOTS, FPS = 188, 13, 25
BITRATE = PACKET * SLOTS * FPS  # bytes per second: 61100
VIDEO, AUDIO, PMT_PID = 0x100, 0x101, 0x1000
MAGIC = b"ACECLIENT-LAB"


def crc32_mpeg(data):
    crc = 0xFFFFFFFF
    for byte in data:
        crc ^= byte << 24
        for _ in range(8):
            crc = (crc << 1) ^ 0x04C11DB7 if crc & 0x80000000 else crc << 1
            crc &= 0xFFFFFFFF
    return crc


def section(body):
    return body + struct.pack(">I", crc32_mpeg(body))


PAT = section(
    bytes([0x00, 0xB0, 13, 0, 1, 0xC1, 0, 0, 0, 1, 0xE0 | PMT_PID >> 8, PMT_PID & 0xFF])
)
PMT = section(
    bytes([0x02, 0xB0, 23, 0, 1, 0xC1, 0, 0, 0xE0 | VIDEO >> 8, VIDEO & 0xFF, 0xF0, 0])
    + bytes([0x1B, 0xE0 | VIDEO >> 8, VIDEO & 0xFF, 0xF0, 0])  # H.264
    + bytes([0x0F, 0xE0 | AUDIO >> 8, AUDIO & 0xFF, 0xF0, 0])
)  # AAC


def ts(pid, cc, payload, start):
    head = bytes([0x47, (0x40 if start else 0) | pid >> 8, pid & 0xFF, 0x10 | cc & 15])
    return head + payload[:184].ljust(184, b"\xff")


def pes(sid, pts, es):
    stamp = [
        0x21 | (pts >> 29 & 0x0E),
        pts >> 22 & 0xFF,
        pts >> 14 & 0xFE | 1,
        pts >> 7 & 0xFF,
        pts << 1 & 0xFE | 1,
    ]
    return bytes([0, 0, 1, sid, 0, 0, 0x80, 0x80, 5, *stamp]) + es


def filler(frame, slot, size):
    """Bytes no other packet has: its own position, then a hash chain."""
    head = MAGIC + struct.pack(">QB", frame, slot)
    out, seed = bytearray(head), head
    while len(out) < size:
        seed = hashlib.sha256(seed).digest()
        out += seed
    return bytes(out[:size])


def packet(n, pts_shift=0, cc_shift=0):
    """The n-th packet of the stream, optionally remuxed (shifted PTS and CCs,
    identical coded video elementary stream)."""
    frame, slot = divmod(n, SLOTS)
    pts = (90000 + frame * 90000 // FPS + pts_shift) % (1 << 33)
    if slot == 0:
        return ts(0, frame + cc_shift, b"\x00" + PAT, True)
    if slot == 1:
        return ts(PMT_PID, frame + cc_shift, b"\x00" + PMT, True)
    if slot == 2:
        return ts(
            AUDIO, frame + cc_shift, pes(0xC0, pts, filler(frame, slot, 160)), True
        )
    if slot == 3:
        nal = 0x65 if frame % FPS == 0 else 0x41  # IDR once a second, else a P slice
        es = b"\x00\x00\x00\x01" + bytes([nal]) + filler(frame, slot, 150)
        return ts(VIDEO, frame * 10 + cc_shift, pes(0xE0, pts, es), True)
    return ts(VIDEO, frame * 10 + slot - 3 + cc_shift, filler(frame, slot, 184), False)


def position(pkt):
    """n of a packet that carries its position (slots 4 and up), else None."""
    i = pkt.find(MAGIC)
    if i != 4 or len(pkt) < 4 + len(MAGIC) + 9:
        return None
    frame, slot = struct.unpack(">QB", pkt[4 + len(MAGIC) : 4 + len(MAGIC) + 9])
    return frame * SLOTS + slot


def first_packet(data):
    """Where the first whole packet starts: a reader can start mid-packet (the
    official client sends pieces, not packets)."""
    for o in range(PACKET):
        if all(data[o + k * PACKET : o + k * PACKET + 1] == b"\x47" for k in range(3)):
            return o
    return 0


def check(data):
    """(bytes matched, discontinuities, bytes that matched nothing): where the
    output is the stream, packet for packet, and where it jumped. A packet cut
    short at either end isn't counted."""
    o = first_packet(data)
    pkts = [data[i : i + PACKET] for i in range(o, len(data) - PACKET + 1, PACKET)]
    owner = [None] * len(pkts)  # n of the stream's packet each one is
    expect, jumps = None, 0  # n of the next packet, while in step with the stream
    for k, pkt in enumerate(pkts):
        if expect is not None and pkt == packet(expect):
            owner[k], expect = expect, expect + 1
            continue
        n = position(pkt)
        if n is None or pkt != packet(n):
            continue  # matches nothing: wait for a packet that says where it is
        if expect is not None and n != expect:
            jumps += 1
        owner[k], expect = n, n + 1
        # the packets right before it may be the first ones of its frame
        b = 1
        while k - b >= 0 and owner[k - b] is None and pkts[k - b] == packet(n - b):
            owner[k - b] = n - b
            b += 1
    matched = sum(o is not None for o in owner) * PACKET
    return matched, jumps, len(pkts) * PACKET - matched


def check_remux(data):
    """Verify a remuxed stream where repeats had shifted PTS/CCs (so Marker
    inserted discontinuity packets and PTS/CCs may shift after each repeat,
    and the boundary frame before a repeat can be emitted once again).
    Returns (bytes matched, bad jumps, unmatched bytes, discontinuity markers)."""
    o = first_packet(data)
    pkts = [data[i : i + PACKET] for i in range(o, len(data) - PACKET + 1, PACKET)]
    matched = bad_jumps = unmatched = markers = 0
    last_frame = None
    for pkt in pkts:
        if pkt[0] != 0x47:
            unmatched += PACKET
            continue
        afc = (pkt[3] >> 4) & 3
        # adaptation-field-only discontinuity marker inserted by Marker
        if afc == 2 and pkt[4] > 0 and (pkt[5] & 0x80):
            markers += 1
            matched += PACKET
            continue
        pid = (pkt[1] & 0x1F) << 8 | pkt[2]
        if pid in (0, PMT_PID, AUDIO):
            matched += PACKET
            continue
        if pid != VIDEO:
            unmatched += PACKET
            continue
        if pkt[1] & 0x40:  # video PES start (slot 3): verify coded ES
            if len(pkt) >= 23 and pkt[4:8] == b"\x00\x00\x01\xe0":
                es_off = 4 + 9 + pkt[12]
                es = pkt[es_off:]
                i = es.find(MAGIC)
                if i == 5 and len(es) >= i + len(MAGIC) + 9:
                    frame, slot = struct.unpack(
                        ">QB", es[i + len(MAGIC) : i + len(MAGIC) + 9]
                    )
                    nal = 0x65 if frame % FPS == 0 else 0x41
                    want = b"\x00\x00\x00\x01" + bytes([nal]) + filler(frame, 3, 150)
                    if slot == 3 and es.startswith(want):
                        if last_frame is not None and not (
                            last_frame <= frame <= last_frame + 2
                        ):
                            bad_jumps += 1
                        last_frame = (
                            max(last_frame, frame) if last_frame is not None else frame
                        )
                        matched += PACKET
                        continue
            unmatched += PACKET
            continue
        n = position(pkt)
        if n is None:
            unmatched += PACKET
            continue
        frame, slot = divmod(n, SLOTS)
        if slot >= 4 and pkt[4:] == filler(frame, slot, 184):
            if last_frame is not None and not (last_frame <= frame <= last_frame + 2):
                bad_jumps += 1
            last_frame = max(last_frame, frame) if last_frame is not None else frame
            matched += PACKET
        else:
            unmatched += PACKET
    return matched, bad_jumps, unmatched, markers


def steps(profile):
    """(wall time, first packet, packets, pts_shift, cc_shift) to send, as the
    profile says: the new stream in segments, each sent whole once its last
    second has gone by (as an emitter fed by HLS gets it), and every repeat,
    the last seconds of the stream again (byte-for-byte for "repeat", or with
    shifted PTS and continuity counters for "remux"), sent at once. Then the
    stream goes on where it was, and on, at its bitrate, once the profile is over."""
    per_sec, n, at = SLOTS * FPS, 0, 0.0
    pts_shift, cc_shift = 0, 0
    seg = round(profile["segment"] * FPS) * SLOTS
    for step in profile["steps"]:
        kind, secs = step[0], step[1]
        size = round(secs * FPS) * SLOTS  # whole frames
        if kind == "live":
            end = n + size
            while n < end:
                k = min(seg, end - n)
                at = (n + k) / per_sec
                yield at, n, k, pts_shift, cc_shift
                n += k
        elif kind == "remux":  # shifted PTS/DTS and changed CCs, identical ES
            shift_secs = step[2] if len(step) > 2 else 2.0
            pts_shift = (pts_shift + round(shift_secs * 90000)) % (1 << 33)
            cc_shift = (cc_shift + 7) % 16
            yield at, n - size, size, pts_shift, cc_shift
        else:  # "repeat": what was sent last, again, right away
            yield at, n - size, size, pts_shift, cc_shift
    while True:
        yield (n + SLOTS) / per_sec, n, SLOTS, pts_shift, cc_shift
        n += SLOTS


class Stream(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "video/mp2t")
        self.end_headers()
        t0, n = time.monotonic(), 0
        try:
            if self.server.profile:
                for at, first, k, pts_shift, cc_shift in steps(self.server.profile):
                    if (wait := t0 + at - time.monotonic()) > 0:
                        time.sleep(wait)
                    self.wfile.write(
                        b"".join(
                            packet(first + i, pts_shift, cc_shift) for i in range(k)
                        )
                    )
            while True:
                due = t0 + n / (SLOTS * FPS)
                if (wait := due - time.monotonic()) > 0:
                    time.sleep(wait)
                self.wfile.write(b"".join(packet(n + k) for k in range(SLOTS)))
                n += SLOTS
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, *a):
        pass


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


def main():
    if sys.argv[1:2] == ["serve"]:
        server = Server(("127.0.0.1", int(sys.argv[2])), Stream)
        server.profile = None
        if len(sys.argv) > 3:
            with open(sys.argv[3]) as f:
                server.profile = json.load(f)
        server.serve_forever()
    elif sys.argv[1:2] == ["check"]:
        args = sys.argv[2:]
        remux = "--remux" in args
        args = [a for a in args if a != "--remux"]
        try:
            with open(args[0], "rb") as f:
                data = f.read()
        except OSError as e:
            sys.exit(f"check: {e}")
        least = int(args[1]) if len(args) > 1 else 1
        start = first_packet(data)
        end = (len(data) - start) % PACKET  # where the reader stopped
        if remux:
            matched, jumps, lost, markers = check_remux(data)
            print(
                f"check: {len(data)} bytes; matched {matched}; discontinuities {jumps}; "
                f"unmatched {lost}; markers {markers}; "
                f"part packets: {start} at the start, {end} at the end"
            )
            ok = matched >= least and jumps == 0 and lost == 0 and markers > 0
        else:
            matched, jumps, lost = check(data)
            print(
                f"check: {len(data)} bytes; matched {matched}; discontinuities {jumps}; "
                f"unmatched {lost}; part packets: {start} at the start, {end} at the end"
            )
            ok = matched >= least and jumps == 0 and lost == 0
        if not ok:
            print(f"check: FAIL (wanted at least {least} bytes, all matched, no jump)")
        sys.exit(0 if ok else 1)
    elif sys.argv[1:2] == ["bitrate"]:
        print(BITRATE)
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
