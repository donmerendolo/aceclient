"""Fakes several tests share."""

import struct
from types import SimpleNamespace


def transport(**changes):
    """A channel's transport file, tiny: 1 s per piece (content_len / bitrate),
    a piece being 8 bytes of video + 4 of signature, in chunks of 4."""
    t = SimpleNamespace(
        infohash=bytes(20),
        name="Test channel",
        content_id="ab" * 20,
        content_len=8,
        bitrate=8,
        piece_len=12,
        chunk_len=4,
        n_chunks=3,
        verify=lambda piece: True,
    )
    t.__dict__.update(changes)
    return t


# a LAST_PIECE_V2 as the official client passes on the emitter's (docs/protocolo.md):
# version 2, notice at 52, TTL 63 of 64, from 10.0.0.1:8621, its peer id, kind 4
BROADCAST = (
    bytes([0x24])
    + struct.pack(">HHHH", 2, 52, 63, 64)
    + bytes([10, 0, 0, 1])
    + struct.pack(">H", 8621)
    + bytes.fromhex("ab" * 20)
    + bytes(8)
    + bytes([4])
    + bytes(8)
    + b"d1:ai5e1:bi6ee"
)
