"""Incoming peer connections through a VPN's forwarded port (NAT-PMP, as ProtonVPN does).

The VPN gateway gives us a public port on its address and forwards it to the same
port on our tunnel address, where we listen. Only the peer protocol is served there,
and only for channels we have open; nothing is exposed on the home connection.
"""

import asyncio
import contextlib
import logging
import socket
import struct
import time

from .config import cfg
from .peer import HEADER_LEN, PROTOCOL

log = logging.getLogger("ace")

NATPMP_PORT = 5351
LIFETIME = 60  # seconds a mapping lasts; renewed well before it runs out
RENEW_EVERY = 45.0
RETRY_EVERY = 15.0  # after a failed request
MAX_HANDSHAKING = 64  # incoming connections still sending their handshake

swarms = {}  # infohash -> Swarm, for routing incoming connections


def natpmp(gateway, source, request, reply_len):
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
                raise ConnectionError(f"NAT-PMP error {result} from {gateway}")
            return reply
    raise TimeoutError(f"no NAT-PMP answer from {gateway}")


def forward(gateway, source):
    """Ask the gateway for a TCP port; returns (public IP, port)."""
    reply = natpmp(gateway, source, struct.pack(">BB", 0, 0), 12)
    public_ip = socket.inet_ntoa(reply[8:12])
    # ProtonVPN style: internal port 1, any public port; the gateway then forwards the
    # public port it picked to that same port on our side
    reply = natpmp(gateway, source, struct.pack(">BBHHHI", 0, 2, 0, 1, 0, LIFETIME), 16)
    (port,) = struct.unpack(">H", reply[10:12])
    return public_ip, port


class Listener:
    def __init__(self):
        self.server = None
        self.public_ip, self.port, self.address = None, None, None
        self.handshaking = 0

    def is_us(self, addr):
        return self.port is not None and addr == (self.public_ip, self.port)

    async def run(self):
        renew_at = 0.0
        while True:
            want = cfg.vpn.port_forwarding and cfg.vpn.source
            if not want and self.server:
                await self.stop()
                log.warning("port forwarding off: not accepting incoming peers")
            if want and time.monotonic() >= renew_at:
                try:
                    public_ip, port = await asyncio.to_thread(
                        forward, cfg.vpn.gateway, cfg.vpn.source
                    )
                    if (port, cfg.vpn.source) != (self.port, self.address):
                        await self.start(cfg.vpn.source, port)
                    if public_ip != self.public_ip:
                        log.warning("incoming peers reach us at %s:%d", public_ip, port)
                    self.public_ip = public_ip
                    renew_at = time.monotonic() + RENEW_EVERY
                except (OSError, ConnectionError) as e:
                    log.warning("port forwarding via %s failed: %r", cfg.vpn.gateway, e)
                    await self.stop()
                    renew_at = time.monotonic() + RETRY_EVERY
            await asyncio.sleep(1)

    async def start(self, address, port):
        await self.stop()
        self.server = await asyncio.start_server(self.handle, address, port)
        self.address, self.port = address, port
        log.warning("listening for peers on %s:%d", address, port)

    async def stop(self):
        if self.server:
            self.server.close()
            with contextlib.suppress(Exception):
                await self.server.wait_closed()
        self.server, self.public_ip, self.port, self.address = None, None, None, None

    async def handle(self, reader, writer):
        addr = "%s:%d" % writer.get_extra_info("peername")[:2]  # noqa: UP031
        if self.handshaking >= MAX_HANDSHAKING:
            writer.close()
            return
        self.handshaking += 1
        try:
            hs = await asyncio.wait_for(reader.readexactly(HEADER_LEN), 10)
        except (OSError, TimeoutError, asyncio.IncompleteReadError) as e:
            log.info("incoming %s: no handshake (%r)", addr, e)
            writer.close()
            return
        finally:
            self.handshaking -= 1
        if hs[1 : 1 + len(PROTOCOL)] != PROTOCOL:
            log.info("incoming %s: not the Ace Stream protocol", addr)
            writer.close()
        elif (swarm := swarms.get(hs[26:46])) is None:
            log.info("incoming %s: for a channel we don't have open", addr)
            writer.close()
        elif not swarm.accept(reader, writer, hs):
            log.info("incoming %s: refused (already connected or full)", addr)
            writer.close()


listener = Listener()
