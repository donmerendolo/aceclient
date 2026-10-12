import base64
import hashlib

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
