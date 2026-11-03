import http.server
import threading

import pytest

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
