import struct
from types import SimpleNamespace

import fake
from hypothesis import given
from hypothesis import strategies as st

from aceclient.bencode import bencode
from aceclient.wire import (
    BITFIELD,
    EXTEND,
    HAVE,
    MYINFO,
    PEX_ENTRY,
    decode_bitfield,
    decode_broadcast,
    decode_extend,
    decode_have,
    decode_myinfo,
    pex_message,
    pex_peers,
    valid_chunk,
)

# a PEERS message from the official engine in the lab: connected to the emitter
# (port 7764) and to an aceclient (port 22966)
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

# another, from the official client: its CRC32 is past 2**31, stored the engine's way
PEERS_HIGH_CRC = bytes.fromhex(
    "050001000000110000006cbc090edb00000000000000002b5700007f000001e9"
    "4a0100000191ff0000000000000000000000000000000f5233302d2d2d2d2d2d"
    "544652504c7a774443514b00000000ffffffffffffffff000000000000000f00"
    "00000000000010000000000000000f02002e192cffffffff2d2d2d2d"
)


def test_pex_message_decodes():
    got = pex_peers(PEERS_MSG)
    assert [(h, p) for h, p, _ in got] == [("127.0.0.1", 7764), ("127.0.0.1", 22966)]
    assert got[1][2] == b"R30------iNJUl7D0hVm"
    assert [(h, p) for h, p, _ in pex_peers(PEERS_HIGH_CRC)] == [("127.0.0.1", 59722)]


def test_our_pex_message_is_laid_out_as_the_engines():
    peers = [("192.0.2.7", 8621, 2, b"R30------abcdefghijk", 1, 5, 19)]
    ours = pex_message(peers)
    assert ours[:16][:1] + ours[3:11] == PEERS_MSG[:1] + PEERS_MSG[3:11]
    assert pex_peers(ours) == [("192.0.2.7", 8621, b"R30------abcdefghijk")]
    entry = PEX_ENTRY.unpack(ours[16:])
    engine = PEX_ENTRY.unpack(PEERS_MSG[16:124])  # the engine's own, of the emitter
    assert entry[8] == engine[8] == 2  # node type
    assert entry[11:13] == (5, 19)  # oldest and newest pieces
    # what neither knew: distance, ping, time from the source; ASN; countries
    assert entry[14:17] == engine[14:17] == (-1, -1, -1)
    assert entry[22:] == engine[22:] == (-1, b"--", b"--")
    # a CRC32 past 2**31 is stored the engine's way, and still reads back
    for i in range(256):
        m = pex_message([("192.0.2.7", 8621, 1, bytes([i]) * 20, 1, 0, 0)])
        if struct.unpack(">i", m[11:15])[0] <= 0:
            assert pex_peers(m)
            break
    else:
        raise AssertionError("no id gave a CRC32 past 2**31")


def test_malformed_pex_messages_give_nothing():
    assert pex_peers(PEERS_MSG[:-1]) == []
    assert pex_peers(b"\x06" + PEERS_MSG[1:]) == []
    assert pex_peers(PEERS_MSG[:16]) == []  # says two peers, carries none
    assert pex_peers(b"") == []
    bad_crc = bytearray(PEERS_MSG)
    bad_crc[-1] ^= 1  # last byte of the last entry, not one we read
    assert pex_peers(bytes(bad_crc)) == []


@given(st.binary(max_size=400))
def test_fuzz_pex(m):
    for _host, port, _pid in pex_peers(m):
        assert 0 <= port < 1 << 16


def test_pure_wire_decoders_handle_valid_and_hostile_messages():
    assert decode_have(bytes([HAVE]) + struct.pack(">Q", 99)) == 99
    assert decode_have(bytes([HAVE]) + b"\x00\x01") is None

    bf = bytes([BITFIELD]) + struct.pack(">QI", 10, 4) + b"\xa0"
    assert decode_bitfield(bf) == (10, 4, b"\xa0")
    assert (
        decode_bitfield(bytes([BITFIELD]) + struct.pack(">QI", 10, 100) + b"\xff")
        is None
    )
    assert decode_bitfield(bf, max_count=2) is None

    assert decode_myinfo(bytes([MYINFO]) + bencode({b"r": 7})) == {b"r": 7}
    assert decode_myinfo(bytes([MYINFO]) + bencode([1, 2])) is None
    assert decode_myinfo(bytes([MYINFO]) + b"x" * 5000) is None

    assert decode_extend(bytes([EXTEND, 0]) + bencode({b"nt": 3})) == {b"nt": 3}
    assert decode_extend(bytes([EXTEND, 1]) + bencode({b"nt": 3})) is None
    assert decode_extend(bytes([EXTEND, 0]) + b"bad") is None

    assert decode_broadcast(fake.BROADCAST) == ("10.0.0.1:8621", "ab" * 20, 4, 63)
    assert decode_broadcast(fake.BROADCAST[:20]) is None

    t = SimpleNamespace(chunk_len=4, piece_len=10, n_chunks=3)
    assert valid_chunk(t, 0, b"0123")
    assert valid_chunk(t, 2, b"89")
    assert not valid_chunk(t, 2, b"890")
    assert not valid_chunk(t, 3, b"")
    assert not valid_chunk(t, -1, b"0123")
