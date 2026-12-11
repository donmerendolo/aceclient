"""Fakes several tests share."""

from types import SimpleNamespace


def transport(**changes):
    """A channel's transport file, tiny: 1 s per piece (content_len / bitrate),
    a piece being 8 bytes of video + 4 of signature, in chunks of 4."""
    t = SimpleNamespace(
        infohash=bytes(20),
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
