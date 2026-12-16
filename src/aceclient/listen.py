"""Incoming peer connections through a VPN's forwarded port (NAT-PMP, as ProtonVPN does).

The VPN gateway gives us a public port on its address and forwards it to the port we
listen on at our tunnel address (the "internal port" of the mapping). Only the peer protocol is served there,
and only for channels we have open; nothing is exposed on the home connection.
"""

import asyncio
import contextlib
import logging
import socket
import struct
import time

from .config import cfg
from .net import hostport
from .peer import HANDSHAKE_TIMEOUT
from .wire import HEADER_LEN, PROTOCOL

log = logging.getLogger("ace")

# seconds a forwarded port is asked for; renewed at half of what the gateway
# grants (RFC 6886); after a failed request, asked again in MAPPING_RETRY
MAPPING_LIFETIME = 60
MAPPING_RETRY = 15.0
MAX_INCOMING_HANDSHAKES = 64  # incoming connections still handshaking

NATPMP_PORT = 5351

swarms = {}  # infohash -> Swarm, for routing incoming connections
pending_metadata = {}  # infohash -> callback(reader, writer, addr, hs) for ut_metadata


def natpmp(gateway, source, request, reply_len, what):
    """One NAT-PMP request/response (RFC 6886), retried on loss."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind((source, 0))  # through the tunnel: the gateway is only reachable there
        s.connect((gateway, NATPMP_PORT))
        for timeout in (0.25, 0.5, 1.0, 2.0):
            s.send(request)
            s.settimeout(timeout)
            try:
                reply = s.recv(64)
            except TimeoutError:
                continue
            if len(reply) < reply_len or reply[1] != 128 + request[1]:
                continue
            (result,) = struct.unpack(">H", reply[2:4])
            if result:
                raise ConnectionError(f"NAT-PMP error {result} from {gateway} ({what})")
            return reply
    raise TimeoutError(f"no NAT-PMP answer from {gateway} ({what})")


def forward(gateway, source, internal, public=0):
    """Ask the gateway to forward a public TCP port (`public` if it can, else any)
    to `internal` on our side; returns (public IP, public port, internal port,
    seconds the gateway grants it for)."""
    reply = natpmp(
        gateway, source, struct.pack(">BB", 0, 0), 12, "asking for the public address"
    )
    public_ip = socket.inet_ntoa(reply[8:12])
    # ProtonVPN's guide asks for internal port 1, but its gateway does forward to the
    # internal port asked for: with 1, peers arrive at port 1, where nobody listens
    request = struct.pack(">BBHHHI", 0, 2, 0, internal, public, MAPPING_LIFETIME)
    reply = natpmp(
        gateway, source, request, 16, f"asking to forward a port to {internal}"
    )
    internal, public, lifetime = struct.unpack(">HHI", reply[8:16])
    return public_ip, public, internal, lifetime


class Listener:
    def __init__(self):
        self.server = None
        self.address, self.local_port = None, None  # where we listen
        self.public_ip, self.port = None, None  # where peers reach us (announced)
        self.handshaking = 0

    def is_us(self, addr):
        return self.port is not None and addr == (self.public_ip, self.port)

    async def run(self):
        renew_at = 0.0
        try:
            while True:
                want = cfg.vpn.port_forwarding and cfg.vpn.source
                if not want and self.server:
                    await self.stop()
                    renew_at = 0.0
                    log.warning("port forwarding off: not accepting incoming peers")
                fixed = cfg.vpn.listen_port
                moved = fixed and self.local_port != fixed
                rebind = bool(self.server and (self.address != cfg.vpn.source or moved))
                if want and (rebind or time.monotonic() >= renew_at):
                    try:
                        if not self.server or rebind:
                            await self.start(cfg.vpn.source)
                        public_ip, port, internal, lifetime = await asyncio.to_thread(
                            forward,
                            cfg.vpn.gateway,
                            cfg.vpn.source,
                            self.local_port,
                            self.port or 0,
                        )
                        if internal != self.local_port:
                            log.warning(
                                "the VPN forwards to port %d, not %d where we listen",
                                internal,
                                self.local_port,
                            )
                        if (public_ip, port) != (self.public_ip, self.port):
                            log.warning(
                                "incoming peers reach us at %s:%d (forwarded to %s:%d)",
                                public_ip,
                                port,
                                self.address,
                                self.local_port,
                            )
                        self.public_ip, self.port = public_ip, port
                        # at half the lifetime granted, as RFC 6886 says (it may be
                        # less than we asked for)
                        renew_at = time.monotonic() + max(1, lifetime) / 2
                    except (OSError, ConnectionError) as e:
                        log.warning(
                            "port forwarding via %s failed: %r", cfg.vpn.gateway, e
                        )
                        await self.stop()
                        renew_at = time.monotonic() + MAPPING_RETRY
                await asyncio.sleep(1)
        finally:
            await self.stop()

    async def start(self, address):
        await self.stop()
        self.server = await asyncio.start_server(
            self.handle, address, cfg.vpn.listen_port
        )
        self.address = address
        self.local_port = self.server.sockets[0].getsockname()[1]
        log.warning("listening for peers on %s:%d", address, self.local_port)

    async def stop(self):
        if hasattr(self.server, "close"):
            self.server.close()
            if hasattr(self.server, "close_clients"):
                self.server.close_clients()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self.server.wait_closed(), 2.0)
        self.server, self.address, self.local_port = None, None, None
        self.public_ip, self.port = None, None

    async def handle(self, reader, writer):
        peername = writer.get_extra_info("peername")
        if not peername:
            writer.close()
            return
        addr = hostport(peername)
        if self.handshaking >= MAX_INCOMING_HANDSHAKES:
            writer.close()
            return
        self.handshaking += 1
        try:
            hs = await asyncio.wait_for(
                reader.readexactly(HEADER_LEN), HANDSHAKE_TIMEOUT
            )
        except (OSError, TimeoutError, asyncio.IncompleteReadError) as e:
            log.debug("incoming %s: no handshake (%r)", addr, e)
            writer.close()
            return
        finally:
            self.handshaking -= 1
        if hs[1 : 1 + len(PROTOCOL)] != PROTOCOL:
            log.debug("incoming %s: not the Ace Stream protocol", addr)
            writer.close()
        elif (swarm := swarms.get(hs[26:46])) is not None:
            if not swarm.peers.accept(reader, writer, hs):
                log.debug("incoming %s: refused (already connected or full)", addr)
                writer.close()
        elif (on_meta := pending_metadata.get(hs[26:46])) is not None:
            on_meta(reader, writer, addr, hs)
        else:
            # peers keep trying channels we had open a while ago: routine, not news
            log.debug("incoming %s: for a channel we don't have open", addr)
            writer.close()


listener = Listener()
