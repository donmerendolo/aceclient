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
    """("1.2.3.4", 8621) -> "1.2.3.4:8621", ("::1", 8621) -> "[::1]:8621"."""
    host, port = addr[0], addr[1]
    return f"[{host}]:{port}" if ":" in str(host) else f"{host}:{port}"


def addr_of(text):
    """The other way: "1.2.3.4:8621" -> ("1.2.3.4", 8621), "[::1]:8621" -> ("::1", 8621)."""
    host, sep, port_s = text.rpartition(":")
    if not sep or not host:
        raise ValueError(f"bad address {text!r}")
    if host.startswith("[") or host.endswith("]"):
        if not (host.startswith("[") and host.endswith("]")):
            raise ValueError(f"bad address {text!r}")
        host = host[1:-1]
    if not host or (":" in host and not text.startswith("[")):
        raise ValueError(f"bad address {text!r}")
    port = int(port_s)
    if not 1 <= port <= 65535:
        raise ValueError(f"port out of range in {text!r}")
    return host, port


def is_local_ip(ip):
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return ip.is_private or ip.is_loopback or ip.is_link_local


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
    return None if is_local_ip(ip) else source()


SCHEMES = ("http", "https")  # urllib would also do ftp:, file: and data:


def via(req, lan_direct):
    # redirects come from outside: never let them bypass the VPN onto the LAN
    if not lan_direct or getattr(req, "_redirected", False):
        return source()
    host = urllib.parse.urlsplit(req.full_url).hostname
    return source_for(host) if host else source()


def _check_connected(sock, lan_check, peer):
    """Verify the actual peer IP after connect: blocks DNS rebinding from
    bypassing the VPN on lan_direct, and records the connected IP for callers."""
    try:
        remote = sock.getpeername()[0]
    except OSError:
        return
    if lan_check and cfg.vpn.source and not is_local_ip(ipaddress.ip_address(remote)):
        sock.close()
        raise ValueError(f"refusing direct connection to public IP {remote}")
    if peer is not None:
        peer.append(remote)


class _HTTPConn(http.client.HTTPConnection):
    def __init__(self, *args, lan_check=False, peer=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._lan_check, self._peer = lan_check, peer

    def connect(self):
        super().connect()
        _check_connected(self.sock, self._lan_check, self._peer)


class _HTTPSConn(http.client.HTTPSConnection):
    def __init__(self, *args, lan_check=False, peer=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._lan_check, self._peer = lan_check, peer

    def connect(self):
        super().connect()
        _check_connected(self.sock, self._lan_check, self._peer)


class _HTTP(urllib.request.HTTPHandler):
    lan_direct = False

    def http_open(self, req):
        src = via(req, self.lan_direct)
        conn = functools.partial(
            _HTTPConn,
            source_address=src,
            lan_check=self.lan_direct and src is None,
            peer=getattr(req, "_peer", None),
        )
        return self.do_open(conn, req)


class _HTTPS(urllib.request.HTTPSHandler):
    lan_direct = False

    def https_open(self, req):
        src = via(req, self.lan_direct)
        conn = functools.partial(
            _HTTPSConn,
            source_address=src,
            lan_check=self.lan_direct and src is None,
            peer=getattr(req, "_peer", None),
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
            new._peer = getattr(req, "_peer", None)
        return new


class _LanHTTP(_HTTP):
    lan_direct = True


class _LanHTTPS(_HTTPS):
    lan_direct = True


_opener = urllib.request.build_opener(_HTTP, _HTTPS, _Redirect)
_lan_opener = urllib.request.build_opener(_LanHTTP, _LanHTTPS, _Redirect)


def http_get(url, timeout=10, lan_direct=False, peer=None):
    """GET an http(s) URL through the VPN. lan_direct: for URLs the operator gave
    (playlist sources), which may be on the LAN, where the VPN can't go.
    If peer (a list) is given, the connected remote IP(s) are appended to it."""
    if urllib.parse.urlsplit(url).scheme not in SCHEMES:
        raise ValueError(f"not an http(s) URL: {url!r}")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    req._peer = peer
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
