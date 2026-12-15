import base64
import contextlib
import email.message
import hashlib
import urllib.error
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fuzz import hostile, mutated
from hypothesis import given
from hypothesis import strategies as st

from aceclient import transport
from aceclient.bencode import bencode
from aceclient.transport import (
    TRANSPORT_IV,
    TRANSPORT_KEY,
    TRANSPORT_MAGIC,
    Transport,
    UnknownContentId,
    content_id,
    resolve_content_id,
)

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
    raw = encrypted({"piece_length": 65536})  # no chunk_length, bitrate
    with pytest.raises(ValueError, match="malformed"):
        transport.Transport(raw)


def test_deeply_nested_transport_file_is_a_value_error():
    # anything else and the resolver takes it for the servers failing, and pauses
    with pytest.raises(ValueError):
        transport.Transport(encrypted(b"l" * 5000))


def test_a_key_that_is_not_rsa_is_refused():
    key = ec.generate_private_key(ec.SECP256R1()).public_key()
    der = key.public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
    with pytest.raises(ValueError, match="not an RSA key"):
        transport.Transport(encrypted(SYNTHETIC | {b"pubkey": der}))


def test_trackers_are_capped():
    urls = [f"udp://192.0.2.1:{p}/announce".encode() for p in range(1000, 1200)]
    t = transport.Transport(encrypted(SYNTHETIC | {b"trackers": urls}))
    assert t.trackers == [u.decode() for u in urls[: transport.MAX_TRACKERS]]


@pytest.mark.parametrize(
    "piece, chunk",
    [
        (1 << 31, 1),  # 2**31 chunks a piece
        (64, 16),  # RSA's 96-byte signature alone
        (1 << 22, 1 << 22),  # chunk bigger than MAX_CHUNK_LEN (2 MB)
        (32 << 20, 1 << 20),  # piece bigger than MAX_PIECE_LEN (16 MB)
    ],
)
def test_absurd_piece_sizes_are_refused(piece, chunk):
    d = SYNTHETIC | {b"piece_length": piece, b"chunk_length": chunk}
    with pytest.raises(ValueError, match="piece size"):
        transport.Transport(encrypted(d))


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


# Made-up transports (no real channel), and the infohash the engine 3.2.11
# itself gives each: its TransportDescriptorBT, called inside a running engine
# (docs/protocolo.md, "Transport file")
SYNTHETIC = {
    b"name": b"Test channel",
    b"authmethod": b"RSA",
    # a key made for this test, nobody's
    b"pubkey": bytes.fromhex(
        "30819f300d06092a864886f70d010101050003818d0030818902818100badd32"
        "5221e154af31c15685757c8f12ecccdf2792e3f5f8c0cd4ba4e7f342c277739e"
        "8ba4eaefe9c866470b081b856aef2a3df8b79ddb93a2d2d5b6de09c59b205fac"
        "3c1699e9f9636d2337b88af573c43a82331a04cc116ff6580016e123bff8ab58"
        "ae7e4d1413e00531cdd607d9cb1cedc9077723f74b1d177672e9533539020301"
        "0001"
    ),
    b"piece_length": 1048576,
    b"chunk_length": 16384,
    b"bitrate": 500000,
    b"trackers": [[b"udp://tracker.example:6969/announce"]],
    b"quality": 0,
    b"categories": [b"sport"],
    b"allow_public_trackers": 1,
}
PROVIDER = {
    b"provider_key": b"0123456789abcdef0123456789abcdef",
    b"provider_sid": b"s" * 64,
    b"permanent": 1,
}
EVERY_KEY = {
    **PROVIDER,
    b"premium": 1,
    b"commerce": 1,
    b"sharing": 1,
    b"private": 1,
    b"license": b"lic",
    b"made_up": 1,  # a key the engine doesn't know: left out
}
# access counts (between provider_sid and sharing); tns in the file doesn't
LATER_KEYS = {**EVERY_KEY, b"access": 1, b"tns": 1}


def encrypted(m):
    """A transport file holding m, as the engine writes them (m: bytes as they are)."""
    plain = m if isinstance(m, bytes) else bencode(m)
    n = 16 - len(plain) % 16
    enc = Cipher(algorithms.AES(TRANSPORT_KEY), modes.CBC(TRANSPORT_IV)).encryptor()
    return TRANSPORT_MAGIC + enc.update(plain + bytes([n]) * n) + enc.finalize()


@pytest.mark.parametrize(
    "extra, engine",
    [
        ({}, "cd9b6219c7ef04acb155a2d0da5253335026306b"),
        # a provider's permanent channel: provider_sid counts, permanent doesn't
        (PROVIDER, "0a1d817f62515685b56e3e462acf9bea572ed5eb"),
        # every optional key at once: their order
        (EVERY_KEY, "296f3be31a543e6dd8f5770de2d97012e0a5ffca"),
        ({b"access": 1}, "47f605d35e47d6f9773d886282eff69a912a164a"),
        ({b"tns": 1}, "cd9b6219c7ef04acb155a2d0da5253335026306b"),
        (LATER_KEYS, "d63cd9e6ff471b16afad49eb106bb3dab98bdb97"),
    ],
)
def test_infohash_is_the_engines(extra, engine):
    assert Transport(encrypted({**SYNTHETIC, **extra})).infohash.hex() == engine


def _acelive_fields():
    value = st.one_of(
        st.integers(-5, 10**7),
        st.binary(max_size=10),
        st.lists(st.binary(max_size=30), max_size=3),
    )
    keys = [b"name", b"piece_length", b"chunk_length", b"bitrate", b"trackers"]
    keys += [b"authmethod", b"pubkey"]
    return st.fixed_dictionaries({}, optional=dict.fromkeys(keys, value)).map(bencode)


@given(st.one_of(_acelive_fields(), mutated(st.just(bencode(SYNTHETIC))), hostile()))
def test_fuzz_transport_file(plain):
    # anything but ValueError: the resolver would take it for the servers failing
    with contextlib.suppress(ValueError):
        transport.Transport(encrypted(plain))


@given(st.binary(max_size=300))
def test_fuzz_transport_file_not_encrypted_right(raw):
    with contextlib.suppress(ValueError):
        transport.Transport(TRANSPORT_MAGIC + raw)


def test_each_request_to_a_resolving_server_is_kept_for_collect(monkeypatch):
    kept = []
    monkeypatch.setattr(transport.collect, "resolve", lambda *a: kept.append(a))
    answers = iter([429, b"", b""])

    def get(url, *a, **k):
        a = next(answers)
        if a == 429:
            h = email.message.Message()
            h["Retry-After"] = "30"
            raise urllib.error.HTTPError(url, 429, "busy", h, None)
        return a

    monkeypatch.setattr(transport, "http_get", get)
    with pytest.raises(UnknownContentId):
        resolve_content_id(CID)
    assert [(k[0], k[3], k[4], k[5][:9]) for k in kept] == [
        (CID, 429, 30.0, "<HTTPErro"),
        (CID, None, None, "unknown"),
        (CID, None, None, "unknown"),
    ]


def test_resolve_prefers_last_working_mirror(monkeypatch):
    monkeypatch.setattr(transport, "_first_host", 0)
    tried = []

    def get(url, *a, **k):
        host = url.split("/")[2]
        tried.append(host)
        if host == transport.RESOLVE_HOSTS[0]:
            raise TimeoutError("dead")
        return b""

    monkeypatch.setattr(transport, "http_get", get)
    with pytest.raises(UnknownContentId):
        resolve_content_id(CID)
    tried.clear()
    with pytest.raises(UnknownContentId):
        resolve_content_id(CID)
    assert transport.RESOLVE_HOSTS[0] not in tried


def test_oversized_rsa_key_and_local_file_and_cache_are_bounded(monkeypatch, tmp_path):
    monkeypatch.setattr(transport, "MAX_RSA_BITS", 512)
    with pytest.raises(ValueError, match="RSA key size"):
        Transport(encrypted(SYNTHETIC))  # SYNTHETIC uses a 1024-bit RSA key
    monkeypatch.setattr(transport, "MAX_RSA_BITS", 4096)

    big = tmp_path / "big.acelive"
    big.write_bytes(b"x" * 64)
    monkeypatch.setattr(transport, "MAX_TRANSPORT_BYTES", 32)
    with pytest.raises(ValueError, match="over 32 bytes"):
        transport.load_source(str(big))

    raw = encrypted(SYNTHETIC)
    monkeypatch.setattr(transport, "MAX_TRANSPORTS", 2)
    monkeypatch.setattr(transport, "_transports", {})
    monkeypatch.setattr(transport, "resolve_content_id", lambda c: raw)
    for i in range(4):
        transport.transport_for(f"{i:040x}")
    assert len(transport._transports) == 2

    h = email.message.Message()
    h["Retry-After"] = "nan"
    assert (
        transport.retry_after(urllib.error.HTTPError("http://x", 429, "", h, None))
        is None
    )
    h.replace_header("Retry-After", "inf")
    assert (
        transport.retry_after(urllib.error.HTTPError("http://x", 429, "", h, None))
        is None
    )
