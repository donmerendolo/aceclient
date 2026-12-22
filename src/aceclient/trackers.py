"""BitTorrent tracker announces (HTTP compact and UDP BEP 15).

UDP announces and scrapes run natively on the asyncio event loop (zero threads);
HTTP ones, and the synchronous entry points kept for callers/tests, block."""

import asyncio
import contextlib
import ipaddress
import random
import socket
import struct
import urllib.parse

from .bencode import bdecode
from .net import http_get, source, udp_socket

UDP_TIMEOUTS = (2.0, 3.0)  # seconds per try of a UDP announce


def announce(url, infohash, peer_id, port, raw=None):
    """The peers worth dialling a tracker gives; `raw` (a list) gets all of them."""
    connected = []
    fn = announce_udp if url.startswith("udp:") else announce_http
    peers = fn(url, infohash, peer_id, port, connected)
    if raw is not None:
        raw.extend(peers)
    if connected:
        # use the actual IP we talked to (no second DNS lookup / rebinding gap)
        tracker_ip = ipaddress.ip_address(connected[-1])
    else:
        host = urllib.parse.urlsplit(url).hostname
        tracker_ip = ipaddress.ip_address(socket.getaddrinfo(host, None)[0][4][0])
    return usable(peers, tracker_ip)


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


def announce_http(url, infohash, peer_id, port, peer=None):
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
        http_get(url + ("&" if "?" in url else "?") + q, sum(UDP_TIMEOUTS), peer=peer)
    )
    if not isinstance(d, dict):
        raise ValueError("malformed tracker response")  # noqa: TRY004
    peers = d.get(b"peers", b"")
    if isinstance(peers, list):
        return [
            (p[b"ip"].decode(errors="replace"), p[b"port"])
            for p in peers
            if isinstance(p, dict)
            and isinstance(p.get(b"ip"), bytes)
            and isinstance(p.get(b"port"), int)
        ]
    if not isinstance(peers, bytes):
        raise ValueError("malformed peers in tracker response")  # noqa: TRY004
    return [
        (
            socket.inet_ntoa(peers[i : i + 4]),
            struct.unpack(">H", peers[i + 4 : i + 6])[0],
        )
        for i in range(0, len(peers) - 5, 6)
    ]


def udp_call(s, url, header, body=b"", expect_action=None, min_len=8):
    """A BEP 15 round trip on s, retransmitted on loss: the answer."""
    tid = random.getrandbits(32)
    for timeout in UDP_TIMEOUTS:
        s.settimeout(timeout)
        s.send(header + struct.pack(">I", tid) + body)
        try:
            d = s.recv(4096)
        except TimeoutError:
            continue
        if len(d) < 8:
            continue
        action, rtid = struct.unpack(">II", d[:8])
        if rtid != tid:
            continue
        if action == 3:
            raise ConnectionError(d[8:].decode(errors="replace"))
        if (expect_action is not None and action != expect_action) or len(d) < min_len:
            continue
        return d
    raise TimeoutError(f"no answer from {url}")


def udp_connect(url):
    """(socket, family, connection id) for a udp:// tracker."""
    u = urllib.parse.urlsplit(url)
    if not u.port:
        raise ValueError(f"no port in {url}")
    s, family = udp_socket(u.hostname, u.port)
    try:
        d = udp_call(
            s, url, struct.pack(">QI", 0x41727101980, 0), expect_action=0, min_len=16
        )
        return s, family, struct.unpack(">Q", d[8:16])[0]
    except BaseException:
        s.close()
        raise


def announce_udp(url, infohash, peer_id, port, peer=None):
    s, family, conn = udp_connect(url)
    with s:
        if peer is not None and hasattr(s, "getpeername"):
            with contextlib.suppress(OSError):
                peer.append(s.getpeername()[0])
        d = udp_call(
            s,
            url,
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
            expect_action=1,
            min_len=20,
        )
        step = 18 if family == socket.AF_INET6 else 6
        return [
            (
                socket.inet_ntop(family, d[i : i + step - 2]),
                struct.unpack(">H", d[i + step - 2 : i + step])[0],
            )
            for i in range(20, len(d) - step + 1, step)
        ]


SCRAPE_BATCH = 74  # infohashes per UDP scrape: what fits in one packet (BEP 15)


def scrape(url, infohashes):
    """{infohash: (seeders, completed, leechers)} for up to SCRAPE_BATCH channels at
    once: counts only, no peers. HTTP: the announce URL with "announce" made
    "scrape", as trackers that scrape do (BEP 48)."""
    infohashes = infohashes[:SCRAPE_BATCH]
    if url.startswith("udp:"):
        s, _, conn = udp_connect(url)
        with s:
            d = udp_call(
                s,
                url,
                struct.pack(">QI", conn, 2),
                b"".join(infohashes),
                expect_action=2,
            )
        return {
            ih: struct.unpack(">III", d[8 + 12 * i : 20 + 12 * i])
            for i, ih in enumerate(infohashes)
            if len(d) >= 20 + 12 * i
        }
    u = urllib.parse.urlsplit(url)
    if "/announce" not in u.path:
        raise ValueError(f"no scrape URL for {url}")
    head, _, tail = u.path.rpartition("/announce")
    q = "&".join(
        "info_hash=" + urllib.parse.quote_from_bytes(ih, safe="") for ih in infohashes
    )
    query = f"{u.query}&{q}" if u.query else q
    scrape_url = urllib.parse.urlunsplit(
        (u.scheme, u.netloc, head + "/scrape" + tail, query, "")
    )
    d = bdecode(http_get(scrape_url, 15))
    files = d.get(b"files") if isinstance(d, dict) else None
    out = {}
    for ih in infohashes:
        f = files.get(ih) if isinstance(files, dict) else None
        if isinstance(f, dict):
            counts = tuple(
                f.get(k) for k in (b"complete", b"downloaded", b"incomplete")
            )
            if all(isinstance(n, int) and n >= 0 for n in counts):
                out[ih] = counts
    return out


class _UdpProtocol(asyncio.DatagramProtocol):
    def __init__(self):
        self.queue = asyncio.Queue()
        self.error = None

    def datagram_received(self, data, addr):
        self.queue.put_nowait(data)

    def error_received(self, exc):
        self.error = exc
        self.queue.put_nowait(None)

    def connection_lost(self, exc):
        if exc is not None:
            self.error = exc
        self.queue.put_nowait(None)


async def _udp_call_async(
    transport, proto, url, header, body=b"", expect_action=None, min_len=8
):
    """Async BEP 15 round trip over a connected DatagramTransport."""
    loop = asyncio.get_running_loop()
    tid = random.getrandbits(32)
    for timeout in UDP_TIMEOUTS:
        transport.sendto(header + struct.pack(">I", tid) + body)
        deadline = loop.time() + timeout
        while True:
            left = deadline - loop.time()
            if left <= 0:
                break
            try:
                d = await asyncio.wait_for(proto.queue.get(), left)
            except TimeoutError:
                break
            if d is None:
                raise proto.error or ConnectionError(f"UDP socket closed for {url}")
            if len(d) < 8:
                continue
            action, rtid = struct.unpack(">II", d[:8])
            if rtid != tid:
                continue
            if action == 3:
                raise ConnectionError(d[8:].decode(errors="replace"))
            if (expect_action is not None and action != expect_action) or len(
                d
            ) < min_len:
                continue
            return d
    raise TimeoutError(f"no answer from {url}")


async def _udp_connect_async(url):
    """(transport, proto, family, remote_ip, conn_id) for a udp:// tracker."""
    u = urllib.parse.urlsplit(url)
    if not u.hostname or not u.port:
        raise ValueError(f"no host or port in {url}")
    src = source()
    family = (socket.AF_INET6 if ":" in src[0] else socket.AF_INET) if src else 0
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(
        u.hostname, u.port, family=family, type=socket.SOCK_DGRAM
    )
    family, _, _, _, addr = infos[0]
    transport, proto = await loop.create_datagram_endpoint(
        _UdpProtocol, remote_addr=addr, local_addr=src
    )
    try:
        d = await _udp_call_async(
            transport,
            proto,
            url,
            struct.pack(">QI", 0x41727101980, 0),
            expect_action=0,
            min_len=16,
        )
        return transport, proto, family, addr[0], struct.unpack(">Q", d[8:16])[0]
    except BaseException:
        transport.close()
        raise


async def announce_async(url, infohash, peer_id, port, raw=None):
    """Async tracker announce: UDP runs on the event loop (0 threads); HTTP in a thread."""
    if not url.startswith("udp:"):
        return await asyncio.to_thread(announce, url, infohash, peer_id, port, raw)
    transport, proto, family, remote_ip, conn = await _udp_connect_async(url)
    try:
        d = await _udp_call_async(
            transport,
            proto,
            url,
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
            expect_action=1,
            min_len=20,
        )
    finally:
        transport.close()
    step = 18 if family == socket.AF_INET6 else 6
    peers = [
        (
            socket.inet_ntop(family, d[i : i + step - 2]),
            struct.unpack(">H", d[i + step - 2 : i + step])[0],
        )
        for i in range(20, len(d) - step + 1, step)
    ]
    if raw is not None:
        raw.extend(peers)
    return usable(peers, ipaddress.ip_address(remote_ip))


async def scrape_async(url, infohashes):
    """Async tracker scrape: UDP runs on the event loop (0 threads); HTTP in a thread."""
    infohashes = infohashes[:SCRAPE_BATCH]
    if not url.startswith("udp:"):
        return await asyncio.to_thread(scrape, url, infohashes)
    transport, proto, _, _, conn = await _udp_connect_async(url)
    try:
        d = await _udp_call_async(
            transport,
            proto,
            url,
            struct.pack(">QI", conn, 2),
            b"".join(infohashes),
            expect_action=2,
        )
    finally:
        transport.close()
    return {
        ih: struct.unpack(">III", d[8 + 12 * i : 20 + 12 * i])
        for i, ih in enumerate(infohashes)
        if len(d) >= 20 + 12 * i
    }
