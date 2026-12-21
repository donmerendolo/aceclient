"""Ace Stream wire protocol constants and pure message decoders."""

import binascii
import socket
import struct

from .bencode import bdecode

# what a peer may send: limits on its data (everything from outside is hostile)
MAX_BITFIELD = 1 << 16  # pieces it may say it has (BITFIELD and HAVE)

PROTOCOL = b"AceStreamProtocol"
HEADER_LEN = 1 + len(PROTOCOL) + 8 + 20  # + reserved bytes and infohash
HANDSHAKE_LEN = HEADER_LEN + 20  # + peer id
CHOKE, UNCHOKE, INTERESTED, HAVE, BITFIELD, REQUEST, PIECE, EXTEND, PING, PONG = (
    0,
    1,
    2,
    4,
    5,
    6,
    7,
    0x14,
    0x22,
    0x23,
)
NOT_INTERESTED, CANCEL = 3, 8
CLOSE = 0x0D  # peer is hanging up (no payload)
MYINFO = 0x0B  # bencoded stats, sent about once a second
HP_REQUEST = 0x0E  # a REQUEST from a peer whose other source was over 5 s late
LOST = 0x0A  # peer hasn't (or no longer has) a piece: asked or announced before
PEERS = 0x0C  # the peers it is connected to (PEX), about once a minute
BROADCAST_V2 = 0x24  # a notice passed on through the swarm, with who originated it
GET_PEERS = 0x26  # ask for a PEERS now: version 1, max count, use cache, external port, extended
PEX_V5 = 3012599  # engine versions above this answer GET_PEERS (docs/protocolo.md)
PIECE_HEADER = 1 + 8 + 8 + 2  # id, index, timestamp, chunk
# for the log: what a peer sent, by name
MSG_NAMES = {
    CHOKE: "CHOKE",
    UNCHOKE: "UNCHOKE",
    INTERESTED: "INTERESTED",
    NOT_INTERESTED: "NOT_INTERESTED",
    HAVE: "HAVE",
    BITFIELD: "BITFIELD",
    REQUEST: "REQUEST",
    HP_REQUEST: "HP_REQUEST",
    PIECE: "PIECE",
    CANCEL: "CANCEL",
    LOST: "LOST",
    MYINFO: "MYINFO",
    PEERS: "PEERS",
    CLOSE: "CLOSE",
    EXTEND: "EXTEND",
    PING: "PING",
    PONG: "PONG",
    BROADCAST_V2: "BROADCAST_V2",
    GET_PEERS: "GET_PEERS",
}
# seen from real peers and not used: apart, as [collect] keeps what MSG_NAMES lacks
UNUSED_NAMES = {0x0F: "BROADCAST", 0x12: "CHANGEPOS"}


def decode_have(m):
    """Piece index from a HAVE message, or None."""
    return struct.unpack(">Q", m[1:9])[0] if len(m) >= 9 else None


def decode_bitfield(m, max_count=MAX_BITFIELD):
    """(first, count, bits) from a BITFIELD message, or None if malformed/oversized."""
    if len(m) < 13:
        return None
    first, count = struct.unpack(">QI", m[1:13])
    bits = m[13:]
    if count > len(bits) * 8 or count > max_count:
        return None
    return first, count, bits


def decode_myinfo(m):
    """Bencoded dict from a MYINFO message, or None."""
    if len(m) >= 4096:
        return None
    try:
        info = bdecode(m[1:])
    except (ValueError, IndexError, TypeError, RecursionError):
        return None
    return info if isinstance(info, dict) else None


def decode_extend(m):
    """Bencoded dict from an EXTEND handshake (sub-id 0), or None."""
    if len(m) <= 2 or m[1] != 0 or len(m) >= 1 << 16:
        return None
    try:
        hs = bdecode(m[2:])
    except (ValueError, IndexError, TypeError, RecursionError):
        return None
    return hs if isinstance(hs, dict) else None


def decode_broadcast(m):
    """(origin_addr, origin_id_hex, kind, ttl) from a BROADCAST_V2 message, or None."""
    if len(m) < 44:
        return None
    port = int.from_bytes(m[13:15], "big")
    return (
        f"{socket.inet_ntoa(m[9:13])}:{port}",
        m[15:35].hex(),
        m[43],
        int.from_bytes(m[5:7], "big"),
    )


def valid_chunk(t, chunk, data):
    """Whether chunk index and byte length match transport t."""
    if not 0 <= chunk < t.n_chunks:
        return False
    size = min(t.chunk_len, t.piece_len - chunk * t.chunk_len)
    return len(data) == size


PEX_ENTRY = struct.Struct(">BHHHHH4sHBibqq20siiiqqqbii2s2s")  # 108 bytes, PEX v5


def pex_message(peers):
    """The payload of a PEERS message (version 5, as the engine's) telling of
    `peers`: (ip, port, node type, peer id, accessible, oldest piece, newest
    piece). Only what we know of each goes in: its speeds as 0, and the rest as
    the engine writes what it doesn't know (-1, "--"), measured on an official
    emitter's PEERS."""
    # speeds, rating, update time, port rating | distance, ping, time from the
    # source, its newest, position, download window, platform, version, ASN, countries
    zeros, unknown = (0,) * 5, (-1, -1, -1, -1, -1, -1, 0, 0, -1, b"--", b"--")
    entries = b"".join(
        PEX_ENTRY.pack(
            accessible,
            *zeros,
            socket.inet_aton(ip),
            port,
            node_type,
            0,
            0,
            oldest,
            newest,
            peer_id,
            *unknown,
        )
        for ip, port, node_type, peer_id, accessible, oldest, newest in peers
    )
    crc = binascii.crc32(entries)  # stored as the engine does past 2**31
    crc = crc if crc < 1 << 31 else (1 << 31) - crc
    return struct.pack(">BHIIiB", 5, len(peers), 17, PEX_ENTRY.size, crc, 0) + entries


def pex_peers(m):
    """(host, port, peer id) of each peer in a PEERS message: the ones its sender
    is connected to, us included. The layout was measured against the official
    engine (docs/protocolo.md); a message that doesn't fit it, or whose CRC32 of
    the entries doesn't match, gives nothing."""
    if len(m) < 16 or m[0] != 5:
        return []
    (count,), (size,) = struct.unpack(">H", m[1:3]), struct.unpack(">I", m[7:11])
    if size < 59 or len(m) != 16 + count * size:
        return []
    crc = binascii.crc32(m[16:])  # the engine stores one past 2**31 as 2**31 - crc
    if struct.unpack(">I", m[11:15])[0] != (
        crc if crc < 1 << 31 else (1 << 31) - crc
    ) % (1 << 32):
        return []
    return [
        (
            socket.inet_ntoa(m[i + 11 : i + 15]),
            int.from_bytes(m[i + 15 : i + 17]),
            m[i + 39 : i + 59],
        )
        for i in range(16, len(m), size)
    ]
