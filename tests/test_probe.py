import json
import struct
import time
from types import SimpleNamespace

import fake

from aceclient import probe
from aceclient.bencode import bencode
from aceclient.config import cfg


def msg(k, payload=b""):
    return bytes([k]) + payload


def test_what_a_peer_says_is_summed_up_bounded():
    h = probe.Heard()
    h.take(
        msg(0x14, b"\x00" + bencode({b"nt": 1, b"lsp": 59, b"v": 3012600, b"x": b"y"}))
    )
    bits = bytes([0b10100000])
    h.take(msg(5, struct.pack(">QI", 100, 4) + bits))
    for i in (101, 105, 103):
        h.take(msg(4, struct.pack(">Q", i)))
    h.take(msg(0x0B, bencode({b"r": 58})))
    h.take(msg(0x0B, bencode({b"r": 60})))
    h.take(msg(0x24, bytes(42) + b"\x04" + bytes(8) + b"d1:ai1ee"))
    h.take(msg(4, b"\x01"))  # too short: counted, not decoded
    h.take(msg(0x0B, b"not bencode"))
    h.take(msg(5, b"short"))
    assert h.handshake == {"nt": 1, "lsp": 59, "v": 3012600}
    assert h.bitfield == {"first": 100, "count": 4, "n": 2, "lo": 100, "hi": 102}
    assert h.have == {"n": 3, "lo": 101, "hi": 105}
    assert (h.myinfo["first_r"], h.myinfo["last_r"]) == (58, 60)
    assert h.last_piece["n"] == 1 and h.last_piece["last"].endswith(b"d1:ai1ee".hex())
    assert h.counts == {0x14: 1, 5: 2, 4: 4, 0x0B: 3, 0x24: 1}
    json.dumps(h.have)  # what is stored


def test_a_probe_keeps_only_whether_its_piece_was_whole_and_signed():
    t = SimpleNamespace(
        chunk_len=4, piece_len=10, n_chunks=3, verify=lambda p: p == b"0123456789"
    )
    peer, other = SimpleNamespace(forget=lambda idx: None, got_bytes=0), object()
    f = probe.Fetch(t)
    f.peer, f.idx = peer, 7
    assert not f.got_chunk(other, 7, 0, b"0123")  # not the peer asked
    assert not f.got_chunk(peer, 8, 0, b"0123")  # not the piece asked
    f.got_chunk(peer, 7, 2, b"89", ts=1000.0)
    f.got_chunk(peer, 7, 1, b"456")  # wrong size: dropped
    assert f.result is None and f.bytes() == 2
    f.got_chunk(peer, 7, 1, b"4567")
    f.got_chunk(peer, 7, 0, b"0123")
    assert f.result == ("whole", True) and f.made == 1000.0 and f.bytes() == 10
    assert peer.got_bytes == 10  # remembered as a good peer, as a channel's


def test_a_probe_is_a_channel_that_asks_for_one_piece_and_stops_there(monkeypatch):
    sw = probe.ProbeSwarm(fake.transport())
    asked = []

    def fake_ask(f, p, i):
        f.peer, f.idx = p, i
        p.pending[i] = time.monotonic()
        asked.append((p, i))

    monkeypatch.setattr(probe.Fetch, "ask", fake_ask)
    a, b, c = (sw.peers.new_peer((x, 1), False) for x in "abc")
    a.request(5)  # a probe's peers ask for nothing themselves
    for p, have in ((a, 7), (b, 9), (c, 30)):
        sw.connected[p.addr] = p
        sw.recorder.wire(p.addr, "in", struct.pack(">BQ", 4, have))
    a.since = b.since = time.monotonic()  # c is still connecting
    sw.schedule()
    assert asked == []  # choked peers are not asked
    a.choked = b.choked = False
    sw.schedule()
    assert asked == [(b, 9)]  # the newest of the unchoked peers it can ask
    del sw.connected[b.addr]  # it left without sending it: another one
    sw.schedule()
    assert asked[-1] == (a, 7)
    a.choked = True  # choked while fetching: won't keep blocking another peer
    d = sw.peers.new_peer(("d", 1), False)
    d.since, d.choked = time.monotonic(), False
    sw.connected[d.addr] = d
    sw.recorder.wire(d.addr, "in", struct.pack(">BQ", 4, 12))
    sw.schedule()
    assert asked[-1] == (d, 12)
    # the verdict is the channel's own: the one a viewer would get
    now = sw.opened_at + cfg.stream.start_deadline + 1
    assert sw.dead(now).startswith("no video within")
    sw.fetch.result = ("whole", True)
    assert sw.dead(now) == "got its piece"


def test_huge_bitfield_in_probe_is_ignored_fast():
    h = probe.Heard()
    data = b"\xff" * (1 << 21)
    t0 = time.monotonic()
    h.take(msg(5, struct.pack(">QI", 0, len(data) * 8) + data))
    assert time.monotonic() - t0 < 1.0
    assert h.bitfield is None
