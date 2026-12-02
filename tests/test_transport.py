import base64
import hashlib
from pathlib import Path

import pytest

from aceclient import transport
from aceclient.transport import UnknownContentId, content_id, resolve_content_id

CID = "0123456789abcdef0123456789abcdef01234567"  # made up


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


def test_malformed_transport_file_is_a_value_error():
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    body = transport.bencode({"piece_length": 65536})  # no chunk_length, bitrate
    body += bytes([16 - len(body) % 16]) * (16 - len(body) % 16)
    enc = Cipher(
        algorithms.AES(transport.TRANSPORT_KEY), modes.CBC(transport.TRANSPORT_IV)
    ).encryptor()
    raw = transport.TRANSPORT_MAGIC + enc.update(body) + enc.finalize()
    with pytest.raises(ValueError, match="malformed"):
        transport.Transport(raw)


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
