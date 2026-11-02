import base64
import hashlib
from pathlib import Path

import pytest

from aceclient import transport
from aceclient.transport import UnknownContentId, content_id, resolve_content_id

CID = "1e7f5efc1913efaf7042a9b1a49d1f9adc5bc187"


def test_content_id():
    assert content_id("acestream://" + CID.upper()) == CID
    for bad in ("/dev/zero", "http://192.168.1.1/x", CID + "0", "../" + CID):
        assert content_id(bad) is None


def test_unsigned_reply_echoing_the_id_is_refused(monkeypatch):
    forged = b"AceStreamTransport\x00\x02" + b"\x00" * 32
    reply = (
        f"<response><torrent>{base64.b64encode(forged).decode()}</torrent>"
        f"<checksum>{CID}</checksum></response>"
    )
    assert hashlib.sha1(forged).hexdigest() != CID
    monkeypatch.setattr(transport, "http_get", lambda *a, **k: reply.encode())
    with pytest.raises(RuntimeError) as e:
        resolve_content_id(CID)
    assert not isinstance(e.value, UnknownContentId)


def test_empty_answers_mean_unknown(monkeypatch):
    monkeypatch.setattr(transport, "http_get", lambda *a, **k: b"")
    with pytest.raises(UnknownContentId):
        resolve_content_id(CID)


def test_unreachable_servers_are_not_unknown(monkeypatch):
    def down(*a, **k):
        raise TimeoutError

    monkeypatch.setattr(transport, "http_get", down)
    with pytest.raises(RuntimeError) as e:
        resolve_content_id(CID)
    assert not isinstance(e.value, UnknownContentId)


def test_transport_kept_after_first_resolution(monkeypatch, tmp_path):
    raw = (Path(__file__).parent / "data" / "test.acelive").read_bytes()
    calls = []
    monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
    monkeypatch.setattr(transport, "_transports", {})
    monkeypatch.setattr(
        transport, "resolve_content_id", lambda c: calls.append(c) or raw
    )
    assert transport.transport_for(CID) == raw
    monkeypatch.setattr(transport, "_transports", {})  # as after a restart
    assert transport.transport_for(CID) == raw
    assert calls == [CID]
    assert (tmp_path / "transports" / f"{CID}.acelive").read_bytes() == raw


def transport_file(fields):
    """An .acelive with these fields (and the usual live ones)."""
    from cryptography.hazmat.primitives import padding as pad
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    from aceclient.bencode import bencode
    from aceclient.transport import TRANSPORT_IV, TRANSPORT_KEY, TRANSPORT_MAGIC

    m = {b"name": b"Paid", b"piece_length": 65536, b"chunk_length": 16384}
    m |= {b"bitrate": 60000, b"trackers": []} | fields
    padder = pad.PKCS7(128).padder()
    plain = padder.update(bencode(m)) + padder.finalize()
    enc = Cipher(algorithms.AES(TRANSPORT_KEY), modes.CBC(TRANSPORT_IV)).encryptor()
    return TRANSPORT_MAGIC + enc.update(plain) + enc.finalize()


def test_premium_streams_open_only_for_subscribers(monkeypatch):
    import asyncio

    import pytest

    from aceclient import channel
    from aceclient.config import cfg
    from aceclient.swarm import ChannelDead
    from aceclient.transport import Transport

    raw = transport_file({b"premium": 1})
    assert Transport(raw).premium and not Transport(transport_file({})).premium
    monkeypatch.setattr(channel, "load_source", lambda src: Transport(raw))
    monkeypatch.setattr(channel, "live_index", lambda: None)
    opened = []
    monkeypatch.setattr(channel.Channel, "__init__", lambda s, t, i: opened.append(t))
    with pytest.raises(ChannelDead, match="Premium"):
        asyncio.run(channel.Channel.open("x"))
    monkeypatch.setattr(cfg.stream, "premium", True)
    asyncio.run(channel.Channel.open("x"))
    assert opened
