"""Non-P2P traffic (trackers, content id resolution, Ace's index).

All of it leaves from cfg.vpn.source when set, so it can go through a VPN while
peer connections keep using the normal route. DNS still uses the system resolver.
"""

import functools
import http.client
import socket
import urllib.request

from .config import cfg

USER_AGENT = "Mozilla/5.0 (Linux) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/75.0.1233.67 Safari/537.36"


def source():
    return (cfg.vpn.source, 0) if cfg.vpn.source else None


class _HTTP(urllib.request.HTTPHandler):
    def http_open(self, req):
        conn = functools.partial(http.client.HTTPConnection, source_address=source())
        return self.do_open(conn, req)


class _HTTPS(urllib.request.HTTPSHandler):
    def https_open(self, req):
        conn = functools.partial(http.client.HTTPSConnection, source_address=source())
        return self.do_open(conn, req, context=self._context)


_opener = urllib.request.build_opener(_HTTP, _HTTPS)


def http_get(url, timeout=10):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with _opener.open(req, timeout=timeout) as r:
        return r.read()


def udp_socket(host, port):
    """A UDP socket connected to host:port; returns (socket, address family)."""
    src = source()
    family = 0  # any, unless the source address pins it
    if src:
        family = socket.AF_INET6 if ":" in src[0] else socket.AF_INET
    family, _, _, _, addr = socket.getaddrinfo(host, port, family, socket.SOCK_DGRAM)[0]
    s = socket.socket(family, socket.SOCK_DGRAM)
    try:
        if src:
            s.bind(src)
        s.connect(addr)
    except OSError:
        s.close()
        raise
    return s, family
