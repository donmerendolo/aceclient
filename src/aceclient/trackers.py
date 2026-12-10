"""BitTorrent tracker announces (HTTP compact and UDP BEP 15). Blocking: run in a thread."""

import ipaddress
import random
import socket
import struct
import urllib.parse

from .bencode import bdecode
from .config import cfg
from .net import http_get, udp_socket


def announce(url, infohash, peer_id, port, raw=None):
    """The peers worth dialling a tracker gives; `raw` (a list) gets all of them."""
    fn = announce_udp if url.startswith("udp:") else announce_http
    peers = fn(url, infohash, peer_id, port)
    if raw is not None:
        raw.extend(peers)
    host = urllib.parse.urlsplit(url).hostname
    return usable(peers, ipaddress.ip_address(socket.getaddrinfo(host, None)[0][4][0]))


def scope(ip):
    """0 this machine, 1 a private network (LAN, CGNAT, link-local...), 2 the internet."""
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return 0 if ip.is_loopback else 2 if ip.is_global else 1


def usable(peers, tracker):
    """The peers worth dialling. Never an address that is no peer's (0.0.0.0, which
    Linux takes as this machine, port 0, broadcast, multicast, a host name), nor a
    privileged port (a tracker could aim every client at someone's SSH or web
    server), nor one more local than the tracker: a public tracker listing
    127.0.0.1 or 192.168.x.x would have us dial this machine or the LAN, while a
    tracker on them (the lab's, one on the LAN) may."""
    out = []
    for host, port in peers:
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            continue
        v4 = getattr(ip, "ipv4_mapped", None) or ip
        if (
            isinstance(port, int)
            and 1024 <= port <= 65535
            # is_reserved: 240.0.0.0/4, 255.255.255.255 included
            and not (v4.is_unspecified or v4.is_multicast or v4.is_reserved)
            and not (v4.version == 4 and v4.packed[0] == 0)  # 0.0.0.0/8
            and scope(ip) >= scope(tracker)
        ):
            out.append((host, port))
    return out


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
        return [(p[b"ip"].decode(errors="replace"), p[b"port"]) for p in peers]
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
