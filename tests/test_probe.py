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
    h = probe.Heard(start=10.0)
    h.take(
        msg(0x14, b"\x00" + bencode({b"nt": 1, b"lsp": 59, b"v": 3012600, b"x": b"y"})),
        now=10.25,
    )
    bits = bytes([0b10100000])
    h.take(msg(5, struct.pack(">QI", 100, 4) + bits), now=10.5)
    for i, t_at in ((101, 11.2), (105, 11.8), (103, 12.0)):
        h.take(msg(4, struct.pack(">Q", i)), now=t_at)
    h.take(msg(0x0B, bencode({b"r": 58})), now=11.3)
    h.take(msg(0x0B, bencode({b"r": 60})), now=12.3)
    h.take(msg(0x24, bytes(42) + b"\x04" + bytes(8) + b"d1:ai1ee"), now=11.5)
    h.take(msg(4, b"\x01"), now=12.5)  # too short: counted, not decoded
    h.take(msg(0x0B, b"not bencode"), now=12.5)
    h.take(msg(5, b"short"), now=12.5)
    assert h.handshake == {"nt": 1, "lsp": 59, "v": 3012600}
    assert h.bitfield == {"first": 100, "count": 4, "n": 2, "lo": 100, "hi": 102}
    assert h.have == {"n": 3, "lo": 101, "hi": 105}
    assert (h.myinfo["first_r"], h.myinfo["last_r"]) == (58, 60)
    assert h.last_piece["n"] == 1 and h.last_piece["last"].endswith(b"d1:ai1ee".hex())
    assert h.timings == {"hs": 0.25, "bf": 0.5, "have": 1.2, "lp": 1.5}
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
        p.on_message(struct.pack(">BQ", 4, have))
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
    d.on_message(struct.pack(">BQ", 4, 12))
    sw.schedule()
    assert asked[-1] == (d, 12)
    # the verdict is the channel's own: the one a viewer would get
    now = sw.opened_at + cfg.stream.start_deadline + 1
    assert sw.dead(now).startswith("no video within")
    sw.fetch.result = ("whole", True)
    assert sw.dead(now) == "got its piece"


def test_probe_retries_only_pieces_still_announced_by_have():
    sw = probe.ProbeSwarm(fake.transport())
    a, b = (sw.peers.new_peer((x, 1), False) for x in "ab")
    for p, idx in ((a, 8), (b, 9)):
        sw.connected[p.addr] = p
        p.since, p.choked, p.send = time.monotonic(), False, lambda *args: None
        p.on_message(struct.pack(">BQ", probe.HAVE, idx))
    b.on_message(struct.pack(">BQIB", probe.BITFIELD, 10, 1, 0x80))
    sw.schedule()
    assert sw.fetch.peer is b and sw.fetch.idx == 9
    b.on_message(struct.pack(">BQ", 0x0A, 9))  # LOST
    sw.schedule()
    assert sw.fetch.peer is a and sw.fetch.idx == 8
    assert sw.heard[b.addr].have["hi"] == 9  # still in the historical record


def test_probe_does_not_mix_stamps_or_chunks_between_attempts():
    f = probe.Fetch(fake.transport())
    p = SimpleNamespace(got_bytes=0, ask_piece=lambda i: None, forget=lambda i: None)
    f.ask(p, 9)
    f.got_chunk(p, 9, 0, b"aaaa", 1000.0)
    f.ask(p, 10)
    assert f.bytes() == 0 and f.made is None
    for c in range(3):
        f.got_chunk(p, 10, c, b"bbbb", 2000.0)
    assert f.result == ("whole", True) and f.made == 2000.0


def test_huge_bitfield_in_probe_is_ignored_fast():
    h = probe.Heard()
    data = b"\xff" * (1 << 21)
    t0 = time.monotonic()
    h.take(msg(5, struct.pack(">QI", 0, len(data) * 8) + data))
    assert time.monotonic() - t0 < 1.0
    assert h.bitfield is None


def test_probe_targets_deduplicates_by_infohash_and_merges_trackers(monkeypatch):
    t1 = SimpleNamespace(
        content_id="a" * 40,
        infohash=b"\x01" * 20,
        trackers=["udp://t1:1", "udp://t2:1"],
        raw=b"",
        pubkey=None,
        name="Ch A",
    )
    t2 = SimpleNamespace(
        content_id="b" * 40,
        infohash=b"\x01" * 20,
        trackers=["udp://t2:1", "udp://t3:1"],
        raw=b"",
        pubkey=None,
        name="Ch A dup",
    )
    t3 = SimpleNamespace(
        content_id="c" * 40,
        infohash=b"\x02" * 20,
        trackers=["udp://t4:1"],
        raw=b"",
        pubkey=None,
        name="Ch B",
    )
    by_cid = {t.content_id: t for t in (t1, t2, t3)}
    monkeypatch.setattr(
        probe, "listed", lambda: [t1.content_id, t2.content_id, t3.content_id]
    )
    monkeypatch.setattr(probe, "load_source", lambda cid: by_cid[cid])
    monkeypatch.setattr(probe.collect, "transport", lambda t: None)
    targets = probe.probe_targets()
    assert targets == [
        (t1.content_id, ("udp://t1:1", "udp://t2:1", "udp://t3:1")),
        (t3.content_id, ("udp://t4:1",)),
    ]


def test_probe_fetch_ignores_duplicate_chunks_and_heard_ignores_repeat_extend():
    t = SimpleNamespace(piece_len=12, chunk_len=4, n_chunks=3, verify=lambda p: True)
    f = probe.Fetch(t)
    p = SimpleNamespace(got_bytes=0, ask_piece=lambda i: None, forget=lambda i: None)
    f.ask(p, 10)
    f.got_chunk(p, 10, 0, b"aaaa", 1.0)
    f.got_chunk(p, 10, 0, b"aaaa", 1.0)  # duplicate chunk must not inflate got_bytes
    assert p.got_bytes == 4

    h = probe.Heard()
    h.take(msg(20, b"\x00" + bencode({b"nt": 2, b"v": 123})))
    h.take(msg(20, b"\x00" + bencode({b"nt": 1, b"v": 999})))  # repeated EXTEND
    assert h.handshake == {"nt": 2, "v": 123}


def test_probe_targets_include_index_only_when_enabled(monkeypatch):
    from aceclient import probe
    from aceclient.config import cfg

    ih = "d" * 40
    monkeypatch.setattr(probe, "listed", list)
    monkeypatch.setattr(probe, "live_index", lambda: {ih: {"infohash": ih}})

    monkeypatch.setattr(cfg.collect, "include_index", False)
    assert probe.probe_targets() == []

    monkeypatch.setattr(cfg.collect, "include_index", True)
    assert probe.probe_targets() == [(f"infohash:{ih}", ())]
