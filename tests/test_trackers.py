import socket
import struct
from ipaddress import ip_address

import pytest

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
