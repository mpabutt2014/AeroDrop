"""Optional lightweight Captive Portal DNS responder bound strictly to the Direct SoftAP IP."""

from __future__ import annotations

import asyncio
import socket
import struct
from typing import Optional

CAPTIVE_HOSTS = {
    "captive.apple.com",
    "www.apple.com",
    "connectivitycheck.gstatic.com",
    "clients3.google.com",
    "www.msftconnecttest.com",
    "aerodrop.local",
}


def _parse_dns_qname(data: bytes, offset: int = 12) -> tuple[str, int]:
    labels = []
    pos = offset
    end = len(data)
    while pos < end:
        length = data[pos]
        if length == 0:
            return ".".join(labels).lower(), pos + 1
        if length & 0xC0:
            return "", pos + 2
        pos += 1
        labels.append(data[pos : pos + length].decode("ascii", "ignore"))
        pos += length
    return "", pos


def build_dns_a_response(query: bytes, target_ip: str) -> Optional[bytes]:
    """Return a minimal DNS Type-A response pointing to target_ip for captive portal probes."""
    if len(query) < 12:
        return None
    qname, qend = _parse_dns_qname(query, 12)
    if not qname or qend + 4 > len(query):
        return None
    qtype, qclass = struct.unpack("!HH", query[qend : qend + 4])
    if qtype != 1 or qclass != 1:  # Only answer IN A queries
        return None

    txid = query[:2]
    flags = b"\x81\x80"  # Standard response, no error
    counts = struct.pack("!HHHH", 1, 1, 0, 0)
    question = query[12 : qend + 4]
    answer = (
        b"\xc0\x0c"  # Pointer to QNAME at offset 12
        + struct.pack("!HHIH", 1, 1, 30, 4)  # A, IN, TTL=30s, RDLENGTH=4
        + socket.inet_aton(target_ip)
    )
    return txid + flags + counts + question + answer


class _CaptiveDnsProtocol(asyncio.DatagramProtocol):
    def __init__(self, target_ip: str) -> None:
        self._target_ip = target_ip
        self._transport: Optional[asyncio.DatagramTransport] = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self._transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        if not self._transport:
            return
        resp = build_dns_a_response(data, self._target_ip)
        if resp:
            try:
                self._transport.sendto(resp, addr)
            except OSError:
                pass


class CaptiveDnsServer:
    """Binds UDP/53 strictly on the Direct SoftAP IP (never touching normal Wi-Fi DNS)."""

    def __init__(self) -> None:
        self._transport: Optional[asyncio.DatagramTransport] = None

    @property
    def active(self) -> bool:
        return self._transport is not None and not self._transport.is_closing()

    async def start(self, bind_ip: str) -> bool:
        await self.stop()
        if not bind_ip or bind_ip == "127.0.0.1":
            return False
        loop = asyncio.get_running_loop()
        try:
            self._transport, _ = await loop.create_datagram_endpoint(
                lambda: _CaptiveDnsProtocol(bind_ip),
                local_addr=(bind_ip, 53),
            )
            return True
        except OSError:
            # Port 53 requires admin or is already used by Windows ICS DNS — safe fallback to 2-QR flow
            self._transport = None
            return False

    async def stop(self) -> None:
        if self._transport:
            self._transport.close()
            self._transport = None
