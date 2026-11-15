"""A minimal HTTP tracker: every peer that announces an infohash is handed the
others that did, and the seeds given on the command line.

    python tracker.py PORT [SEED_HOST:PORT ...] [--hide-seeds-from PORT]

--hide-seeds-from: never hand the seeds (the emitter) to the peer announcing
that port (the official client): it can get the stream from aceclient alone.
"""

import http.server
import socket
import socketserver
import struct
import sys
import time
import urllib.parse

args = sys.argv[1:]
hidden_from = None
if "--hide-seeds-from" in args:
    i = args.index("--hide-seeds-from")
    hidden_from = int(args[i + 1])
    del args[i : i + 2]
PORT = int(args[0])
SEEDS = [(h, int(p)) for h, p in (a.rsplit(":", 1) for a in args[1:])]
peers = {}  # infohash -> {(host, port): when it last announced}


class Announce(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        q = urllib.parse.parse_qs(
            urllib.parse.urlsplit(self.path).query, encoding="latin1"
        )
        ih = q.get("info_hash", [""])[0].encode("latin1")
        port = int(q.get("port", ["0"])[0])
        me = (self.client_address[0], port)
        sys.stderr.write(f"ANNOUNCE {ih.hex()} {me[0]}:{port}\n")
        known = peers.setdefault(ih, {})
        known[me] = time.time()
        seeds = [] if port == hidden_from else SEEDS
        listed = [*seeds, *(a for a in known if a != me and a not in SEEDS)]
        blob = b"".join(socket.inet_aton(h) + struct.pack(">H", p) for h, p in listed)
        body = b"d8:intervali10e5:peers%d:%se" % (len(blob), blob)
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


Server(("127.0.0.1", PORT), Announce).serve_forever()
