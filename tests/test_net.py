import http.server
import threading

import pytest

from aceclient import net
from aceclient.net import http_get


@pytest.mark.parametrize(
    "url", ["ftp://example.com/x", "file:///etc/passwd", "data:,x"]
)
def test_only_http_urls(url):
    with pytest.raises(ValueError):
        http_get(url)


def test_redirect_to_ftp_refused():
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", "ftp://192.0.2.1/x")
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        with pytest.raises(ValueError, match="redirect"):
            http_get(f"http://127.0.0.1:{srv.server_port}/")
    finally:
        srv.shutdown()
        srv.server_close()


def test_a_response_too_big_is_refused(monkeypatch):
    monkeypatch.setattr(net, "MAX_BODY", 10)

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"x" * (10 if self.path == "/fits" else 11))

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        assert http_get(f"http://127.0.0.1:{srv.server_port}/fits") == b"x" * 10
        with pytest.raises(ValueError, match="over 10 bytes"):
            http_get(f"http://127.0.0.1:{srv.server_port}/big")
    finally:
        srv.shutdown()
        srv.server_close()


def test_redirect_from_lan_direct_never_bypasses_vpn(monkeypatch):
    from aceclient.config import cfg

    monkeypatch.setattr(cfg.vpn, "source", "10.2.0.2")
    req = net.urllib.request.Request("http://127.0.0.1/list.m3u")
    assert net.via(req, lan_direct=True) is None  # configured LAN source goes direct
    fp = type("FP", (), {"close": lambda self: None})()
    redirected = net._Redirect().redirect_request(
        req, fp, 302, "Found", {}, "http://127.0.0.1/internal"
    )
    assert net.via(redirected, lan_direct=True) == ("10.2.0.2", 0)


def test_hostport_and_addr_of_support_ipv4_and_ipv6():
    assert net.hostport(("1.2.3.4", 8621)) == "1.2.3.4:8621"
    assert net.hostport(("::1", 8621)) == "[::1]:8621"
    assert net.addr_of("1.2.3.4:8621") == ("1.2.3.4", 8621)
    assert net.addr_of("[::1]:8621") == ("::1", 8621)
    for bad in ("1.2.3.4", "1.2.3.4:0", "1.2.3.4:70000", "::1:8621", "[::1:8621"):
        with pytest.raises(ValueError):
            net.addr_of(bad)


def test_lan_direct_rejects_dns_rebinding_to_public_ip(monkeypatch):
    from aceclient.config import cfg

    monkeypatch.setattr(cfg.vpn, "source", "10.2.0.2")
    closed = []

    class FakeSock:
        def getpeername(self):
            return ("1.1.1.1", 80)

        def close(self):
            closed.append(True)

    with pytest.raises(ValueError, match="public IP"):
        net._check_connected(FakeSock(), lan_check=True, peer=None)
    assert closed == [True]


def test_http_get_records_connected_peer_ip():
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        ips = []
        assert http_get(f"http://127.0.0.1:{srv.server_port}/", peer=ips) == b"ok"
        assert ips == ["127.0.0.1"]
    finally:
        srv.shutdown()
        srv.server_close()
