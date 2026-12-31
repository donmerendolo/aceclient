import asyncio
import contextlib
import struct
import time
from types import SimpleNamespace

import fake
import pytest
from hypothesis import given
from hypothesis import strategies as st

from aceclient import collect
from aceclient import peer as peer_mod
from aceclient.bencode import bencode
from aceclient.peer import BITFIELD, HAVE, INTERESTED, MYINFO, PING, Peer


def peer(bitrate=100_000):
    swarm = SimpleNamespace(t=fake.transport(bitrate=bitrate, n_chunks=32))
    p = Peer(swarm, ("192.0.2.1", 8621))
    p.sent = []
    p.send = lambda kind, payload: p.sent.append((kind, payload))
    return p


def bitfield(first, count, data):
    return bytes([BITFIELD]) + struct.pack(">QI", first, count) + data


def test_bitfield_decodes_msb_first():
    p = peer()
    p.on_message(bitfield(100, 10, bytes([0b10100000, 0b01000000])))
    assert p.have == {100, 102, 109}


def test_bitfield_shorter_than_its_count_is_ignored():
    p = peer()
    p.on_message(bitfield(0, 17, b"\xff\xff"))
    assert p.have == set()


def test_huge_bitfield_is_ignored_fast():
    p = peer()
    data = b"\xff" * (1 << 21)
    t0 = time.monotonic()
    p.on_message(bitfield(0, len(data) * 8, data))
    # going through its 16 million bits would take seconds; a loaded CI machine
    # can take well over 0.1 s for anything
    assert time.monotonic() - t0 < 1.0
    assert p.have == set()


def test_have_flood_is_capped(monkeypatch):
    monkeypatch.setattr(peer_mod, "MAX_BITFIELD", 100)
    p = peer()
    for i in range(1000):
        p.on_message(bytes([HAVE]) + struct.pack(">Q", i))
    assert len(p.have) == 100


def ping(size, seq=1):
    return bytes([PING]) + struct.pack(">II", seq, size)


def test_ping_answered_with_exact_padding():
    p = peer()
    p.on_message(ping(50_000))
    ((_, payload),) = p.sent
    assert len(payload) == 8 + 50_000


def test_absurd_ping_size_drops_the_peer():
    with pytest.raises(ConnectionError):
        peer(bitrate=100_000).on_message(ping(16 << 20))
    # even with a huge declared bitrate in the transport file, PONG is capped
    with pytest.raises(ConnectionError):
        peer(bitrate=1 << 30).on_message(ping(peer_mod.MAX_PONG + 1))


def test_ping_flood_drops_the_peer():
    p = peer()
    p.on_message(ping(1000))
    with pytest.raises(ConnectionError):
        p.on_message(ping(1000, seq=2))


def test_emitter_recognized_from_its_handshake_not_myinfo():
    from aceclient.bencode import bencode
    from aceclient.peer import EXTEND, MYINFO

    def hs(d):
        return bytes([EXTEND, 0]) + bencode(d)

    p = peer()
    p.on_message(hs({b"nt": 2, b"lsp": 5}))
    assert p.is_emitter and not p.is_support and not p.is_bootstrap
    support = peer()  # a support node sends MYINFO u too: not the emitter
    support.on_message(hs({b"nt": 3}))
    support.on_message(bytes([MYINFO]) + bencode({b"a": 1, b"u": 1}))
    assert support.is_support and not support.is_emitter and not support.is_bootstrap
    boot = peer()
    boot.on_message(hs({b"nt": 4}))
    assert boot.is_bootstrap and not boot.is_emitter and not boot.is_support
    for junk in (
        hs({b"nt": b"2"}),
        hs({b"nt": True}),
        hs({}),
        bytes([EXTEND, 0]) + b"garbage",
    ):
        q = peer()
        q.on_message(junk)
        assert not q.is_emitter and not q.is_support and not q.is_bootstrap


def test_requests_are_served_only_when_unchoked_and_valid():
    from aceclient.peer import LOST, REQUEST

    p = peer()
    p.swarm.upload = SimpleNamespace(
        chunk=lambda idx, chunk: (1.0, b"data") if (idx, chunk) == (7, 0) else None
    )
    req = lambda idx, chunk: bytes([REQUEST]) + struct.pack(">QH", idx, chunk)
    p.on_message(req(7, 0))
    assert not p.uploads  # choked: ignored
    p.am_choking = False
    p.on_message(req(7, 0))
    p.on_message(req(8, 0))  # a piece we don't have: LOST, so it asks elsewhere
    p.on_message(req(7, 99))  # one we have, a chunk it doesn't have: ignored
    assert list(p.uploads) == [(7, 0)]
    assert p.sent == [(LOST, struct.pack(">Q", 8))]


def test_a_high_priority_request_is_served_as_a_request():
    from aceclient.peer import HP_REQUEST

    p = peer()
    p.am_choking = False
    p.swarm.upload = SimpleNamespace(chunk=lambda idx, chunk: (1.0, b"data"))
    p.on_message(bytes([HP_REQUEST]) + struct.pack(">QH", 7, 0))
    assert list(p.uploads) == [(7, 0)]


def real_peer():
    from aceclient.peer import Peer

    return Peer(SimpleNamespace(t=SimpleNamespace(n_chunks=32)), ("x", 1))


def test_an_idle_peer_keeps_its_speed_and_a_mute_one_is_slow():
    p = real_peer()
    for t in range(10):
        p.delivered(100.0 + t / 10, 100_000)
    p.got_bytes = 1_000_000
    fast = p.rate(101.0)
    assert fast == 1_000_000  # 1 MB over the 1 s it took
    assert p.rate(200.0) == fast  # nothing asked of it since: not slow
    q = real_peer()
    q.pending[7] = 200.0
    assert q.rate(202.0) is None  # just asked: unknown yet
    assert q.rate(200.0 + peer_mod.RATE_WINDOW + 1) == 0.0  # asked, and nothing


# a PEERS message from the official engine in the lab, for rate-limit testing
PEERS_MSG = bytes.fromhex(
    "050002000000110000006c4f1f304100012c9800002c99000000007f0000011e"
    "54020000019801000000000000000000000000000000135233302d2d2d2d2d2d"
    "352e6647316b7777347a4bffffffffffffffffffffffff000000000000001300"
    "00000000000013000000000000001302002e192cffffffff2d2d2d2d00000000"
    "0000002a7800007f00000159b60100000194ff00000000000000000000000000"
    "0000135233302d2d2d2d2d2d694e4a556c37443068566d00000000ffffffffff"
    "ffffff00000000000000130000000000000014000000000000001302002e192c"
    "ffffffff2d2d2d2d"
)


def test_peers_are_asked_for_only_from_engines_that_answer():
    from aceclient.bencode import bencode
    from aceclient.peer import EXTEND, GET_PEERS

    new, old = peer(), peer()
    new.on_message(bytes([EXTEND, 0]) + bencode({b"v": 3021100}))
    old.on_message(bytes([EXTEND, 0]) + bencode({b"v": 3012500}))
    new.on_message(bytes([EXTEND, 0]) + bencode({b"v": 3021100}))  # again: not twice
    assert new.sent == [(GET_PEERS, struct.pack(">iibbb", 1, 50, 1, 1, 0))]
    assert old.sent == []


def test_peers_are_passed_on_only_where_they_can_be_dialled():
    from aceclient.peer import GET_PEERS, PEERS
    from aceclient.wire import pex_peers

    def other(addr, incoming=False, **kw):
        o = Peer(None, addr, incoming)
        o.since, o.peer_id, o.have = 1.0, addr[0].encode().ljust(20, b"-"), {3, 9}
        o.__dict__.update(kw)
        return o

    them = [
        other(("5.6.7.1", 8621)),  # dialled by us: at the port we dialled
        other(("5.6.7.2", 50000), True, listen_port=8622),  # it came: its port
        other(("5.6.7.3", 50001), True),  # it came and never said its port
        other(("5.6.7.4", 8621), private=True),  # it asked to stay unknown
        other(("5.6.7.5", 8621), node_type=3),  # Ace's support node
        other(("192.168.1.9", 8621)),  # on our LAN: not for a peer on the internet
        other(("5.6.7.6", 8621), since=None),  # not connected yet
    ]
    p = peer()
    p.addr = ("9.9.9.9", 8621)  # public: LAN peers stay out
    p.swarm.connected = {o.addr: o for o in [*them, p]}
    ask = bytes([GET_PEERS]) + struct.pack(">iibbb", 1, 50, 1, 1, 0)
    p.on_message(ask)
    assert p.sent == []  # its version isn't known yet: it may not read them
    p.version = 3021100
    p.on_message(ask)  # asked right after its handshake: answered
    ((kind, payload),) = p.sent
    p.on_message(ask)
    assert len(p.sent) == 1  # asked again at once: no more often than every 15 s
    assert kind == PEERS
    assert [(h, port) for h, port, _ in pex_peers(payload)] == [
        ("5.6.7.1", 8621),
        ("5.6.7.2", 8622),
    ]


def test_nothing_is_written_to_a_peer_that_hung_up():
    written = []
    closing = [False]
    transport = SimpleNamespace(is_closing=lambda: closing[0])
    p = Peer(SimpleNamespace(), ("1.2.3.4", 1))
    p.writer = SimpleNamespace(transport=transport, write=written.append)
    p.send(INTERESTED)
    closing[0] = True  # it reset the connection; we haven't read that yet
    for _ in range(50):
        p.send(INTERESTED)
    assert len(written) == 1


def test_a_close_hangs_up_at_once():
    from aceclient.peer import CLOSE, PEERS, Closed

    p = Peer(SimpleNamespace(), ("1.2.3.4", 1))
    p.seen[PEERS] += 1  # it passed on its peers first, as a full engine does
    with pytest.raises(Closed):
        p.on_message(bytes([CLOSE]))


def test_myinfo_keeps_only_its_letters():
    p = peer()
    p.on_message(bytes([MYINFO]) + bencode({"r": 5, "made_up": 1}))
    p.on_message(bytes([MYINFO]) + bencode({f"x{i}": 1 for i in range(100)}))
    assert p.info == {b"r": 5}


@given(st.lists(st.tuples(st.integers(0, 255), st.binary(max_size=80)), max_size=20))
def test_fuzz_messages(msgs):
    # an exception closes that one connection, which is fine; taking long is not
    p = peer()
    p.swarm.pieces = SimpleNamespace(got_chunk=lambda *a: False)
    p.swarm.upload = SimpleNamespace(rechoke=lambda: None, chunk=lambda i, c: None)
    p.swarm.peers = SimpleNamespace(from_pex=lambda *a: None)
    p.pump = lambda: None
    for k, body in msgs:
        t0 = time.monotonic()
        with contextlib.suppress(Exception):  # see above
            p.on_message(bytes([k]) + body)
        assert time.monotonic() - t0 < 0.5


def test_a_broadcast_is_kept_once_per_originator_and_kind(monkeypatch):
    kept = []
    monkeypatch.setattr(collect, "broadcast", lambda sw, sender, m: kept.append(m))
    p = peer()
    m = fake.BROADCAST
    p.on_message(m)
    p.on_message(m)  # the emitter's next piece: the same originator
    p.on_message(m[:-3] + b"7ee")  # the emitter's next piece, another number
    p.on_message(m[:43] + bytes([7]) + m[44:])  # another kind
    p.on_message(m[:43] + bytes([7]) + m[44:])  # the same notice again
    p.on_message(m[:43] + bytes([7]) + m[44:-3] + b"7ee")  # what it says changed
    p.on_message(m[:30])  # too short to say who: ignored
    assert len(kept) == 3


def test_the_first_few_of_a_message_aceclient_does_not_handle_are_kept(monkeypatch):
    kept = []
    monkeypatch.setattr(collect, "unknown", lambda sw, sender, m: kept.append(m))
    p = peer()
    for _ in range(10):
        p.on_message(bytes([0x12]) + bytes(12))  # CHANGEPOS
    p.on_message(bytes([0x0F]))  # BROADCAST (version 1)
    assert [m[0] for m in kept] == [0x12] * 4 + [0x0F]


def test_the_engine_version_and_platform_are_kept_for_collect(monkeypatch):
    from aceclient.peer import EXTEND

    kept = []
    monkeypatch.setattr(collect, "node", lambda sw, addr, *a: kept.append(a))
    peer().on_message(
        bytes([EXTEND, 0]) + bencode({b"nt": 1, b"v": 3021100, b"platform": 2})
    )
    peer().on_message(bytes([EXTEND, 0]) + bencode({b"nt": 1, b"v": b"3.2"}))
    assert kept == [(1, 3021100, 2), (1, None, None)]


def test_lost_forgets_a_pending_piece_at_once():
    from aceclient.peer import LOST

    p = peer()
    p.have = {10, 11}
    p.request(10)
    assert 10 in p.pending and p.inflight
    assert p.on_message(bytes([LOST]) + struct.pack(">Q", 10)) is True
    assert 10 not in p.have and 10 not in p.pending and not p.queue and not p.inflight


def test_truncated_peer_messages_are_ignored():
    from aceclient.peer import PIECE

    p = peer()
    for msg in (
        bytes([PIECE]) + b"\x00" * 5,
        bytes([HAVE]) + b"\x00" * 3,
        bytes([BITFIELD]) + b"\x00" * 5,
        bytes([PING]) + b"\x00" * 4,
    ):
        assert p.on_message(msg) is False


def test_duplicate_or_unrequested_chunks_do_not_inflate_rate():
    from aceclient.peer import PIECE
    from aceclient.schedule import Pieces

    t = fake.transport(n_chunks=4, piece_len=16, chunk_len=4)
    connected = {}
    pieces = Pieces(t, connected, lambda: 1.0, lambda *a: None)
    sw = SimpleNamespace(t=t, connected=connected, pieces=pieces)
    p = Peer(sw, ("192.0.2.1", 8621))
    p.send = lambda *a: None
    p.request(10)
    msg0 = bytes([PIECE]) + struct.pack(">QdH", 10, 1.0, 0) + b"abcd"
    p.on_message(msg0)
    # resending the same chunk (no longer in flight) is ignored
    for _ in range(10):
        assert p.on_message(msg0) is False
    assert p.got_chunks == 1 and p.got_bytes == 4 and p.delivery_bytes == 4
    # a second peer that was also asked for chunk 0 still gets credit for delivering it
    q = Peer(sw, ("192.0.2.2", 8621))
    q.send = lambda *a: None
    q.request(10, chunks=[0])
    q.on_message(msg0)
    assert q.got_chunks == 1 and q.got_bytes == 4 and q.delivery_bytes == 4


def test_duplicate_have_and_repeated_extend_and_pex_spam_are_ignored(monkeypatch):
    from aceclient.peer import EXTEND, PEERS

    p = peer()
    nodes, pex = [], []
    monkeypatch.setattr(collect, "node", lambda *a: nodes.append(a))
    p.swarm.peers = SimpleNamespace(from_pex=lambda *a: pex.append(a))
    # duplicate HAVE returns False (does not re-trigger scheduler)
    have = bytes([HAVE]) + struct.pack(">Q", 42)
    assert p.on_message(have) is True
    assert p.on_message(have) is False
    # EXTEND processed only once per peer (prevents collect.node / log spam)
    ext = bytes([EXTEND, 0]) + bencode({b"nt": 2, b"v": 3021100})
    p.on_message(ext)
    p.on_message(ext)
    assert len(nodes) == 1
    # PEERS rate-limited per peer
    p.on_message(bytes([PEERS]) + PEERS_MSG)
    p.on_message(bytes([PEERS]) + PEERS_MSG)
    assert len(pex) == 1


def test_upload_stopped_while_waiting_for_the_rate_limit(monkeypatch):
    from aceclient.upload import Uploads

    async def run():
        p = peer()
        p.writer = SimpleNamespace(transport=SimpleNamespace(is_closing=lambda: False))
        p.am_choking = False
        up = p.swarm.upload = Uploads(p.swarm.t, {}, lambda: 1.0)
        up.keep(10, b"x" * 12, 1.0)
        p.uploads.append((10, 0))
        p.upload_ready.set()

        async def throttle(n):
            monkeypatch.setattr(peer_mod.cfg.upload, "keep", 0.0)

        up.throttle = throttle
        task = asyncio.create_task(p.uploader())
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not p.uploads and not p.sent and not up.uploaded

    asyncio.run(run())


def test_recent_rate_drops_to_zero_when_silent_or_choked():
    p = peer()
    p.delivered(10.0, 500_000)
    assert p.rate(11.0) == 500_000.0 and p.recent_rate(11.0) == 500_000.0
    # after RATE_WINDOW with nothing pending (e.g. choked), rate() keeps last_rate
    # for the download scheduler, while recent_rate() drops to 0 for tit-for-tat/status
    assert p.rate(20.0) == 500_000.0
    assert p.recent_rate(20.0) == 0.0


def test_lost_ignores_unknown_pieces_and_caps_huge_messages():
    from aceclient.peer import LOST

    p = peer()
    # unknown piece in LOST returns False (does not re-trigger scheduler)
    assert p.on_message(bytes([LOST]) + struct.pack(">Q", 999)) is False
    # known piece in LOST returns True and removes it
    p.have.add(42)
    assert p.on_message(bytes([LOST]) + struct.pack(">Q", 42)) is True
    assert 42 not in p.have
    # huge 2 MB LOST message is bounded fast
    huge = bytes([LOST]) + struct.pack(">Q", 1) * 200_000
    t0 = time.monotonic()
    assert p.on_message(huge) is False
    assert time.monotonic() - t0 < 0.5
