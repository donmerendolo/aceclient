"""Outgoing traffic helpers.

Everything (peers too, see peer.py) leaves from cfg.vpn.source when it is set, so it
all goes through a VPN and fails rather than leaks when the VPN is down. The one
exception is the playlist sources the operator configured: when they are on this
machine or the LAN, which the VPN can't reach, they are fetched directly. URLs from
anywhere else (transport files, trackers, redirects) never get to go direct. DNS still
uses the system resolver.
"""

import functools
import http.client
import ipaddress
import socket
import urllib.parse
import urllib.request

from .config import cfg

MAX_BODY = (
    32 << 20
)  # bytes of a response at most (Ace's index, the largest, is ~0.4 MB)
USER_AGENT = "Mozilla/5.0 (Linux) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/75.0.1233.67 Safari/537.36"


def hostport(addr):
    """("1.2.3.4", 8621) -> "1.2.3.4:8621", as peers are written down."""
    return f"{addr[0]}:{addr[1]}"


def addr_of(text):
    """The other way: "1.2.3.4:8621" -> ("1.2.3.4", 8621)."""
    host, _, port = text.rpartition(":")
    return host, int(port)


def source():
    return (cfg.vpn.source, 0) if cfg.vpn.source else None


def source_for(host):
    """source(), except for this machine and the LAN, which the VPN can't reach."""
    if not cfg.vpn.source:
        return None
    try:
        ip = ipaddress.ip_address(socket.getaddrinfo(host, None)[0][4][0])
    except (OSError, ValueError):
        return source()
    return None if ip.is_private or ip.is_loopback or ip.is_link_local else source()


SCHEMES = ("http", "https")  # urllib would also do ftp:, file: and data:


def via(req, lan_direct):
    # redirects come from outside: never let them bypass the VPN onto the LAN
    if not lan_direct or getattr(req, "_redirected", False):
        return source()
    host = urllib.parse.urlsplit(req.full_url).hostname
    return source_for(host) if host else source()


class _HTTP(urllib.request.HTTPHandler):
    lan_direct = False

    def http_open(self, req):
        conn = functools.partial(
            http.client.HTTPConnection, source_address=via(req, self.lan_direct)
        )
        return self.do_open(conn, req)


class _HTTPS(urllib.request.HTTPSHandler):
    lan_direct = False

    def https_open(self, req):
        conn = functools.partial(
            http.client.HTTPSConnection, source_address=via(req, self.lan_direct)
        )
        return self.do_open(conn, req, context=self._context)


class _Redirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlsplit(newurl).scheme not in SCHEMES:
            fp.close()  # the redirect's own response: nobody else will read it
            raise ValueError(f"refusing a redirect to {newurl!r}")
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None:
            new._redirected = True
        return new


class _LanHTTP(_HTTP):
    lan_direct = True


class _LanHTTPS(_HTTPS):
    lan_direct = True


_opener = urllib.request.build_opener(_HTTP, _HTTPS, _Redirect)
_lan_opener = urllib.request.build_opener(_LanHTTP, _LanHTTPS, _Redirect)


def http_get(url, timeout=10, lan_direct=False):
    """GET an http(s) URL through the VPN. lan_direct: for URLs the operator gave
    (playlist sources), which may be on the LAN, where the VPN can't go."""
    if urllib.parse.urlsplit(url).scheme not in SCHEMES:
        raise ValueError(f"not an http(s) URL: {url!r}")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    opener = _lan_opener if lan_direct else _opener
    with opener.open(req, timeout=timeout) as r:
        data = r.read(MAX_BODY + 1)
    if len(data) > MAX_BODY:  # a tracker or server from anywhere: never without end
        raise ValueError(f"response over {MAX_BODY} bytes from {url!r}")
    return data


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
