"""BitTorrent tracker announces (HTTP compact and UDP BEP 15). Blocking: run in a thread."""

import random
import socket
import struct
import urllib.parse

from .bencode import bdecode
from .config import cfg
from .net import http_get, udp_socket


def announce(url, infohash, peer_id, port):
    fn = announce_udp if url.startswith("udp:") else announce_http
    return fn(url, infohash, peer_id, port)


def announce_http(url, infohash, peer_id, port):
    q = urllib.parse.urlencode(
        {
            "info_hash": infohash,
            "peer_id": peer_id,
            "port": port,
            "uploaded": 0,
            "downloaded": 0,
            "left": 1024,
            "compact": 1,
            "numwant": 200,
            "no_peer_id": 1,
        }
    )
    d = bdecode(
        http_get(url + ("&" if "?" in url else "?") + q, sum(cfg.trackers.timeouts))
    )
    peers = d.get(b"peers", b"")
    if isinstance(peers, list):
        return [(p[b"ip"].decode(), p[b"port"]) for p in peers]
    return [
        (
            socket.inet_ntoa(peers[i : i + 4]),
            struct.unpack(">H", peers[i + 4 : i + 6])[0],
        )
        for i in range(0, len(peers) - 5, 6)
    ]


def announce_udp(url, infohash, peer_id, port):
    u = urllib.parse.urlsplit(url)
    if not u.port:
        raise ValueError(f"no port in {url}")
    s, family = udp_socket(u.hostname, u.port)
    with s:

        def call(header, body=b""):  # BEP 15 round trip, retransmitted on loss
            tid = random.getrandbits(32)
            for timeout in cfg.trackers.timeouts:
                s.settimeout(timeout)
                s.send(header + struct.pack(">I", tid) + body)
                try:
                    d = s.recv(4096)
                except TimeoutError:
                    continue
                action, rtid = struct.unpack(">II", d[:8])
                if rtid != tid:
                    continue
                if action == 3:
                    raise ConnectionError(d[8:].decode(errors="replace"))
                return d
            raise TimeoutError(f"no answer from {url}")

        conn = struct.unpack(">Q", call(struct.pack(">QI", 0x41727101980, 0))[8:16])[0]
        d = call(
            struct.pack(">QI", conn, 1),
            struct.pack(
                ">20s20sQQQIIIiH",
                infohash,
                peer_id,
                0,
                1024,
                0,
                2,
                0,
                random.getrandbits(32),
                -1,
                port,
            ),
        )
        step = 18 if family == socket.AF_INET6 else 6
        return [
            (
                socket.inet_ntop(family, d[i : i + step - 2]),
                struct.unpack(">H", d[i + step - 2 : i + step])[0],
            )
            for i in range(20, len(d) - step + 1, step)
        ]
