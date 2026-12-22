import asyncio
import struct

import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from aceclient import listen, metadata
from aceclient.bencode import bencode
from aceclient.transport import TRANSPORT_IV, TRANSPORT_KEY, TRANSPORT_MAGIC, Transport
from aceclient.wire import EXTEND, HANDSHAKE_LEN, PROTOCOL, decode_extend


def make_transport_bytes(
    name=b"Test Channel", trackers=(b"udp://t1.example:2710/announce",)
):
    m = {
        b"name": name,
        b"authmethod": b"None",
        b"piece_length": 65536,
        b"chunk_length": 16384,
        b"bitrate": 500000,
        b"trackers": [[u] for u in trackers],
    }
    plain = bencode(m)
    pad = 16 - (len(plain) % 16)
    enc = Cipher(algorithms.AES(TRANSPORT_KEY), modes.CBC(TRANSPORT_IV)).encryptor()
    return TRANSPORT_MAGIC + enc.update(plain + bytes([pad]) * pad) + enc.finalize()


def test_infohash_parsers():
    ih = "a" * 40
    assert metadata.valid_infohash(ih.upper()) == ih
    assert metadata.valid_infohash("short") is None
    assert metadata.valid_infohash("g" * 40) is None
    assert metadata.infohash_of(f"infohash:{ih.upper()}") == ih
    assert metadata.infohash_of(f"acestream:?infohash={ih}") == ih
    assert metadata.infohash_of(ih) is None
    assert metadata.infohash_of(f"acestream://{ih}") is None


def test_parse_ut_metadata_reply_verifies_infohash_and_bounds():
    raw = make_transport_bytes()
    t = Transport(raw)
    body = bencode({b"msg_type": 1, b"full": 1, b"total_size": len(raw)}) + raw
    got = metadata.parse_ut_metadata_reply(body, t.infohash)
    assert got is not None and got[0].infohash == t.infohash and got[1] == raw

    # Wrong infohash (hostile peer substituting another channel / pubkey) is rejected
    assert metadata.parse_ut_metadata_reply(body, b"\x00" * 20) is None
    # Mismatched total_size is rejected
    bad_size = bencode({b"msg_type": 1, b"full": 1, b"total_size": len(raw) + 1}) + raw
    assert metadata.parse_ut_metadata_reply(bad_size, t.infohash) is None
    # Non-full or reject message is rejected
    rej = bencode({b"msg_type": 2, b"piece": 0})
    assert metadata.parse_ut_metadata_reply(rej, t.infohash) is None
    # Malformed bencode is rejected cleanly (no crash)
    assert metadata.parse_ut_metadata_reply(b"not-bencode", t.infohash) is None


def test_resolve_infohash_fetches_from_peer_skips_support_and_caches(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
    monkeypatch.setattr(metadata, "_ih_transports", {})
    raw = make_transport_bytes(b"Live Via Metadata")
    expected = Transport(raw)
    ih_hex = expected.infohash.hex()
    support_asked = []

    async def peer_server(nt, send_raw=None):
        async def handle(reader, writer):
            try:
                hs = await reader.readexactly(HANDSHAKE_LEN)
                assert hs[1 : 1 + len(PROTOCOL)] == PROTOCOL
                writer.write(
                    bytes([len(PROTOCOL)])
                    + PROTOCOL
                    + bytes(8)
                    + expected.infohash
                    + b"R30------"
                    + b"0" * 11
                )
                ext = b"\x00" + bencode(
                    {b"m": {b"ut_metadata": 2}, b"ace_metadata_version": 1, b"nt": nt}
                )
                writer.write(struct.pack(">IB", 1 + len(ext), EXTEND) + ext)
                await writer.drain()
                while True:
                    hdr = await reader.readexactly(4)
                    (length,) = struct.unpack(">I", hdr)
                    msg = await reader.readexactly(length)
                    if msg[0] == EXTEND and msg[1] == 0:
                        assert decode_extend(msg) is not None
                    elif msg[0] == EXTEND and msg[1] == 2:
                        if nt == 3:
                            support_asked.append(True)
                            return
                        reply_body = (
                            bencode(
                                {
                                    b"msg_type": 1,
                                    b"full": 1,
                                    b"total_size": len(send_raw),
                                }
                            )
                            + send_raw
                        )
                        out = bytes([2]) + reply_body
                        writer.write(struct.pack(">IB", 1 + len(out), EXTEND) + out)
                        await writer.drain()
                        return
            except (asyncio.IncompleteReadError, OSError):
                pass
            finally:
                writer.close()

        srv = await asyncio.start_server(handle, "127.0.0.1", 0)
        return srv, srv.sockets[0].getsockname()[1]

    async def run():
        # 1) Support node (nt=3): must never be asked ut_metadata
        # 2) Hostile peer (nt=1) returning wrong channel: must be rejected
        # 3) Good emitter (nt=2) returning the real .acelive: must succeed
        wrong_raw = make_transport_bytes(b"Wrong Channel")
        s_sup, p_sup = await peer_server(3)
        s_bad, p_bad = await peer_server(1, wrong_raw)
        s_ok, p_ok = await peer_server(2, raw)
        monkeypatch.setattr(
            metadata,
            "announce",
            lambda url, ih, pid, port: [
                ("127.0.0.1", p_sup),
                ("127.0.0.1", p_bad),
                ("127.0.0.1", p_ok),
            ],
        )
        try:
            got = await metadata.resolve_infohash(ih_hex, deadline=5.0)
        finally:
            for s in (s_sup, s_bad, s_ok):
                s.close()
                await s.wait_closed()
        assert got.infohash == expected.infohash
        assert got.name == "Live Via Metadata"
        assert not support_asked
        assert (tmp_path / "transports" / f"ih-{ih_hex}.acelive").is_file()

        # Second call hits disk cache even after clearing memory cache and failing announce
        monkeypatch.setattr(metadata, "_ih_transports", {})
        monkeypatch.setattr(
            metadata,
            "announce",
            lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should use cache")),
        )
        cached = await metadata.resolve_infohash(ih_hex)
        assert cached.infohash == expected.infohash
        assert cached.name == "Live Via Metadata"

    asyncio.run(run())


def test_resolve_infohash_uses_incoming_peer_when_port_forwarded(monkeypatch, tmp_path):
    monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
    monkeypatch.setattr(metadata, "_ih_transports", {})
    raw = make_transport_bytes(b"Incoming NAT Peer")
    expected = Transport(raw)
    ih_hex = expected.infohash.hex()

    async def run():
        # Start a local listener and connect to it as a NAT-traversing nt=1 peer
        srv = await asyncio.start_server(listen.listener.handle, "127.0.0.1", 0)
        port = srv.sockets[0].getsockname()[1]
        monkeypatch.setattr(listen.listener, "port", port)
        monkeypatch.setattr(listen.listener, "public_ip", "203.0.113.1")
        monkeypatch.setattr(metadata, "announce", lambda *a, **kw: [])

        async def incoming_peer():
            await asyncio.sleep(0.1)
            r, w = await asyncio.open_connection("127.0.0.1", port)
            try:
                w.write(
                    bytes([len(PROTOCOL)])
                    + PROTOCOL
                    + bytes(8)
                    + expected.infohash
                    + b"R30------"
                    + b"1" * 11
                )
                ext = b"\x00" + bencode(
                    {b"m": {b"ut_metadata": 2}, b"ace_metadata_version": 1, b"nt": 1}
                )
                w.write(struct.pack(">IB", 1 + len(ext), EXTEND) + ext)
                await w.drain()
                await r.readexactly(HANDSHAKE_LEN)
                while True:
                    hdr = await r.readexactly(4)
                    (length,) = struct.unpack(">I", hdr)
                    msg = await r.readexactly(length)
                    if msg[0] == EXTEND and msg[1] == 2:
                        body = (
                            bencode(
                                {b"msg_type": 1, b"full": 1, b"total_size": len(raw)}
                            )
                            + raw
                        )
                        out = bytes([2]) + body
                        w.write(struct.pack(">IB", 1 + len(out), EXTEND) + out)
                        await w.drain()
                        return
            finally:
                w.close()

        peer_task = asyncio.create_task(incoming_peer())
        try:
            got = await metadata.resolve_infohash(ih_hex, deadline=5.0)
        finally:
            await peer_task
            srv.close()
            await srv.wait_closed()
        assert got.infohash == expected.infohash
        assert got.name == "Incoming NAT Peer"

    asyncio.run(run())


def test_resolve_infohash_raises_when_no_peer_answers(monkeypatch):
    monkeypatch.setattr(metadata, "_ih_transports", {})
    monkeypatch.setattr(metadata, "announce", lambda *a, **kw: [])
    with pytest.raises(metadata.ResolveFailed):
        asyncio.run(metadata.resolve_infohash("b" * 40, deadline=0.5))


def test_an_infohash_is_dead_only_if_a_tracker_answered(monkeypatch):
    monkeypatch.setattr(metadata, "_ih_transports", {})
    monkeypatch.setattr(metadata, "cached_transport_for_infohash", lambda ih: None)

    def unreachable(*a, **kw):
        raise OSError("no route")

    monkeypatch.setattr(metadata, "announce", unreachable)
    with pytest.raises(metadata.ResolveFailed) as e:
        asyncio.run(metadata.resolve_infohash("d" * 40, deadline=0.5))
    assert not isinstance(e.value, metadata.NoPeerHasIt)  # the way failed: 502
    monkeypatch.setattr(metadata, "announce", lambda *a, **kw: [])
    with pytest.raises(metadata.NoPeerHasIt):  # nobody has it: dead, 503
        asyncio.run(metadata.resolve_infohash("d" * 40, deadline=0.5))


def test_ih_transports_cache_is_bounded(monkeypatch):
    monkeypatch.setattr(metadata, "_ih_transports", {})
    monkeypatch.setattr(metadata, "MAX_IH_TRANSPORTS", 3)
    for i in range(5):
        metadata._cache_ih_transport(f"{i:040x}", b"raw")
    assert list(metadata._ih_transports) == [f"{i:040x}" for i in (2, 3, 4)]
