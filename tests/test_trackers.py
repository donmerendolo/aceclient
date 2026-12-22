import asyncio
import socket
import struct
from ipaddress import ip_address

import pytest
from fuzz import hostile
from hypothesis import given
from hypothesis import strategies as st

from aceclient import trackers
from aceclient.bencode import bencode
from aceclient.trackers import usable

PUBLIC = ip_address("1.1.1.1")  # a tracker on the internet


def test_junk_and_local_addresses_from_a_public_tracker_are_dropped():
    peers = [
        ("8.8.8.8", 8621),  # the one real peer
        ("0.0.0.0", 0),
        ("0.0.0.0", 65535),  # Linux dials this machine
        ("0.1.2.3", 8621),
        ("127.0.0.1", 8621),
        ("192.168.1.10", 8621),
        ("10.0.0.1", 8621),
        ("100.64.0.1", 8621),
        ("169.254.0.1", 8621),
        ("255.255.255.255", 8621),
        ("239.1.1.1", 8621),
        ("8.8.4.4", 22),  # someone's SSH
        ("8.8.4.4", 0),
        ("::ffff:127.0.0.1", 8621),
        ("::1", 8621),
        ("localhost", 8621),
        ("8.8.4.4", "8621"),
    ]
    assert usable(peers, PUBLIC) == [("8.8.8.8", 8621)]


def test_a_tracker_on_this_machine_or_the_lan_may_list_peers_there():
    peers = [("127.0.0.1", 8621), ("192.168.1.10", 8621), ("8.8.8.8", 8621)]
    assert usable(peers, ip_address("127.0.0.1")) == peers
    assert usable(peers, ip_address("192.168.1.2")) == peers[1:]
    assert usable([("0.0.0.0", 8621)], ip_address("127.0.0.1")) == []


class FakeTracker:
    """A UDP tracker: answers connect, then the scrape with counts per infohash."""

    def __init__(self, counts):
        self.counts, self.sent = counts, []

    def settimeout(self, t):
        pass

    def send(self, d):
        self.sent.append(d)

    def recv(self, n):
        _conn, action, tid = struct.unpack(">QII", self.sent[-1][:16])
        head = struct.pack(">II", action, tid)
        if action == 0:
            return head + struct.pack(">Q", 7)
        asked = len(self.sent[-1][16:]) // 20
        return head + b"".join(struct.pack(">III", *c) for c in self.counts[:asked])

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass

    def close(self):
        pass


def test_a_udp_scrape_asks_for_many_channels_at_once(monkeypatch):
    fake = FakeTracker([(3, 1, 2), (0, 0, 0)])
    monkeypatch.setattr(trackers, "udp_socket", lambda h, p: (fake, socket.AF_INET))
    a, b = b"a" * 20, b"b" * 20
    assert trackers.scrape("udp://t.example:80/announce", [a, b]) == {
        a: (3, 1, 2),
        b: (0, 0, 0),
    }
    assert fake.sent[-1][16:] == a + b  # one request for both
    fake.counts = fake.counts[:1]  # a short answer: only what it covers
    assert trackers.scrape("udp://t.example:80", [a, b]) == {a: (3, 1, 2)}


def test_an_http_scrape_uses_the_scrape_url(monkeypatch):
    asked = []

    def get(url, timeout):
        asked.append(url)
        return bencode(
            {
                b"files": {
                    b"a" * 20: {b"complete": 4, b"downloaded": 9, b"incomplete": 1},
                    b"b" * 20: {b"complete": b"junk"},
                }
            }
        )

    monkeypatch.setattr(trackers, "http_get", get)
    got = trackers.scrape("http://t.example/x/announce?k=1", [b"a" * 20, b"b" * 20])
    assert got == {b"a" * 20: (4, 9, 1)}  # the junk one left out
    assert asked[0].startswith("http://t.example/x/scrape?k=1&info_hash=aaaa")
    with pytest.raises(ValueError):
        trackers.scrape("http://t.example/tracker", [b"a" * 20])
    asked.clear()
    trackers.scrape("http://t.example/x/announce?next=/announce", [b"a" * 20])
    assert asked[0].startswith(
        "http://t.example/x/scrape?next=/announce&info_hash=aaaa"
    )


def _peer_lists():
    value = st.one_of(
        st.integers(-5, 70000),
        st.binary(max_size=16),
        st.lists(st.integers(), max_size=2),
    )
    entry = st.dictionaries(st.sampled_from([b"ip", b"port"]), value, max_size=2)
    peers = st.one_of(st.binary(max_size=60), st.lists(entry, max_size=3))
    return st.builds(lambda p: bencode({b"peers": p}), peers)


def _dialable(peers):
    for host, port in peers:
        assert isinstance(host, str) and isinstance(port, int)
        assert 1024 <= port <= 65535


@given(st.one_of(_peer_lists(), hostile()))
def test_fuzz_http_announce(body):
    # any error is a tracker failing (the caller logs it); what comes back must be
    # peers worth dialling
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(trackers, "http_get", lambda *a, **k: body)
        try:
            peers = trackers.announce(
                "http://192.0.2.1/announce", bytes(20), bytes(20), 1
            )
        except Exception:  # noqa: BLE001 - see above
            return
    _dialable(peers)


class _UDP:
    """A UDP tracker answering with made-up data, to the right transaction id."""

    def __init__(self, replies):
        self.replies, self.tid = list(replies), 0

    def settimeout(self, t):
        pass

    def send(self, d):
        self.tid = struct.unpack(">I", d[12:16])[0]

    def recv(self, n):
        action, rest = self.replies.pop(0) if self.replies else (0, b"")
        return (struct.pack(">II", action, self.tid) + rest)[:n]

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


@given(
    st.binary(max_size=8),
    st.integers(0, 3),
    st.binary(max_size=200),
    st.sampled_from([socket.AF_INET, socket.AF_INET6]),
)
def test_fuzz_udp_announce(conn, action, body, family):
    s = _UDP([(0, conn), (action, body)])
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(trackers, "udp_socket", lambda host, port: (s, family))
        try:
            peers = trackers.announce(
                "udp://192.0.2.1:1/announce", bytes(20), bytes(20), 1
            )
        except Exception:  # noqa: BLE001 - a tracker failing
            return
    _dialable(peers)


@given(hostile())
def test_fuzz_http_scrape(body):
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(trackers, "http_get", lambda *a, **k: body)
        try:
            counts = trackers.scrape("http://192.0.2.1/announce", [bytes(20)])
        except ValueError:
            return
    assert all(isinstance(n, int) for c in counts.values() for n in c)


def test_announce_uses_connected_ip_without_second_dns_lookup(monkeypatch):
    # A public tracker answering with 127.0.0.1 must have that peer rejected
    # even if a second DNS lookup (rebinding) would return 127.0.0.1.
    body = bencode({b"peers": [{b"ip": b"127.0.0.1", b"port": 8621}]})

    def fake_get(url, timeout, peer=None):
        if peer is not None:
            peer.append("1.1.1.1")
        return body

    monkeypatch.setattr(trackers, "http_get", fake_get)
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("unexpected DNS lookup")),
    )
    assert (
        trackers.announce("http://tracker.example/announce", bytes(20), bytes(20), 6881)
        == []
    )


def test_scrape_ignores_negative_counts(monkeypatch):
    ih = bytes(20)
    monkeypatch.setattr(
        trackers,
        "http_get",
        lambda *a, **k: bencode(
            {b"files": {ih: {b"complete": -1, b"downloaded": 0, b"incomplete": 0}}}
        ),
    )
    assert trackers.scrape("http://tracker.example/announce", [ih]) == {}


def test_async_udp_announce_and_scrape_on_event_loop(monkeypatch):
    class Server(asyncio.DatagramProtocol):
        def connection_made(self, transport):
            self.transport = transport

        def datagram_received(self, data, addr):
            _conn, action, tid = struct.unpack(">QII", data[:16])
            if action == 0:
                self.transport.sendto(struct.pack(">IIQ", 0, tid, 42), addr)
            elif action == 1:
                # 1 peer: 198.51.100.7:8621 + junk 0.0.0.0:0
                peers = (
                    socket.inet_aton("198.51.100.7")
                    + struct.pack(">H", 8621)
                    + socket.inet_aton("0.0.0.0")
                    + struct.pack(">H", 0)
                )
                self.transport.sendto(
                    struct.pack(">IIIII", 1, tid, 60, 1, 2) + peers, addr
                )
            elif action == 2:
                self.transport.sendto(struct.pack(">IIIII", 2, tid, 5, 2, 3), addr)

    async def run():
        loop = asyncio.get_running_loop()
        srv_t, _ = await loop.create_datagram_endpoint(
            Server, local_addr=("127.0.0.1", 0)
        )
        try:
            port = srv_t.get_extra_info("sockname")[1]
            url = f"udp://127.0.0.1:{port}/announce"
            raw = []
            peers = await trackers.announce_async(
                url, b"a" * 20, b"p" * 20, 6881, raw=raw
            )
            assert peers == [("198.51.100.7", 8621)]
            assert raw == [("198.51.100.7", 8621), ("0.0.0.0", 0)]
            counts = await trackers.scrape_async(url, [b"a" * 20])
            assert counts == {b"a" * 20: (5, 2, 3)}
        finally:
            srv_t.close()

    asyncio.run(run())


def test_async_udp_respects_vpn_source(monkeypatch):
    from aceclient.config import cfg

    monkeypatch.setattr(cfg.vpn, "source", "127.0.0.1")
    seen_local = []
    orig = asyncio.BaseEventLoop.create_datagram_endpoint

    async def spy(self, factory, local_addr=None, remote_addr=None, **kw):
        seen_local.append(local_addr)
        raise OSError("stop after spy")

    monkeypatch.setattr(asyncio.BaseEventLoop, "create_datagram_endpoint", spy)
    with pytest.raises(OSError, match="stop after spy"):
        asyncio.run(
            trackers.announce_async(
                "udp://127.0.0.1:9999/announce", b"a" * 20, b"p" * 20, 1
            )
        )
    assert seen_local == [("127.0.0.1", 0)]
    assert orig is not spy
