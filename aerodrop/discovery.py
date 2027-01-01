"""Zero-config local LAN peer auto-discovery via non-blocking UDP Broadcast + Multicast."""

from __future__ import annotations

import asyncio
import json
import platform
import socket
import struct
import time
from dataclasses import dataclass
from typing import Awaitable, Callable, Dict, List, Optional

from .config import AppConfig, DISCOVERY_PORT, MULTICAST_GROUP, list_network_interfaces

PEER_TTL_SECONDS = 7.0
BEACON_INTERVAL_SECONDS = 2.0


@dataclass
class PeerInfo:
    device_id: str
    name: str
    ip: str
    port: int
    os_name: str
    last_seen: float

    def to_dict(self) -> dict:
        return {
            "id": self.device_id,
            "name": self.name,
            "ip": self.ip,
            "port": self.port,
            "os": self.os_name,
            "kind": "pc",
            "last_seen": self.last_seen,
        }


class _DiscoveryProtocol(asyncio.DatagramProtocol):
    def __init__(self, on_packet: Callable[[bytes, tuple[str, int]], None]) -> None:
        self._on_packet = on_packet

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        self._on_packet(data, addr)


class PeerDiscovery:
    """Broadcasts presence and listens for nearby AeroDrop PCs without blocking the event loop."""

    def __init__(
        self,
        config: AppConfig,
        http_port: int,
        on_change: Callable[[], Awaitable[None]],
    ) -> None:
        self.config = config
        self.http_port = http_port
        self._on_change = on_change
        self._peers: Dict[str, PeerInfo] = {}
        self._transport: Optional[asyncio.DatagramTransport] = None
        self._tasks: List[asyncio.Task] = []
        self._running = False

    def list_peers(self) -> List[dict]:
        if self.config.receiving_mode == "off":
            return []
        now = time.time()
        return [
            p.to_dict()
            for p in sorted(self._peers.values(), key=lambda x: x.name.lower())
            if now - p.last_seen <= PEER_TTL_SECONDS
        ]

    def get_peer(self, device_id: str) -> Optional[PeerInfo]:
        peer = self._peers.get(device_id)
        if peer and (time.time() - peer.last_seen <= PEER_TTL_SECONDS):
            return peer
        return None

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        # Warm adapter cache off the event loop once on startup
        await asyncio.to_thread(list_network_interfaces, True)
        loop = asyncio.get_running_loop()

        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        try:
            sock.bind(("", DISCOVERY_PORT))
        except OSError:
            sock.bind(("", 0))

        try:
            mreq = struct.pack(
                "4sl", socket.inet_aton(MULTICAST_GROUP), socket.INADDR_ANY
            )
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        except OSError:
            pass

        self._transport, _ = await loop.create_datagram_endpoint(
            lambda: _DiscoveryProtocol(self._handle_packet),
            sock=sock,
        )

        self._tasks = [
            asyncio.create_task(self._beacon_loop()),
            asyncio.create_task(self._prune_loop()),
            asyncio.create_task(self._adapter_refresh_loop()),
        ]
        if self.config.receiving_mode != "off":
            self._send_packet("hello")

    async def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        self._send_packet("goodbye")
        for task in self._tasks:
            task.cancel()
        self._tasks.clear()
        if self._transport:
            self._transport.close()
            self._transport = None

    def _build_payload(self, msg_type: str) -> bytes:
        payload = {
            "app": "aerodrop",
            "version": 2,
            "type": msg_type,
            "device_id": self.config.device_id,
            "name": self.config.device_name,
            "port": self.http_port,
            "os": platform.system() or "Windows",
        }
        return json.dumps(payload).encode("utf-8")

    def _send_packet(self, msg_type: str) -> None:
        if not self._transport or self._transport.is_closing():
            return
        data = self._build_payload(msg_type)
        targets = [
            ("255.255.255.255", DISCOVERY_PORT),
            (MULTICAST_GROUP, DISCOVERY_PORT),
        ]
        # Non-blocking cached IP lookup!
        active_ip = self.config.cached_active_ip()
        parts = active_ip.split(".")
        if len(parts) == 4 and active_ip != "127.0.0.1":
            targets.append((f"{parts[0]}.{parts[1]}.{parts[2]}.255", DISCOVERY_PORT))

        for addr in targets:
            try:
                self._transport.sendto(data, addr)
            except OSError:
                pass

    def _handle_packet(self, data: bytes, addr: tuple[str, int]) -> None:
        if self.config.receiving_mode == "off":
            return
        try:
            msg = json.loads(data.decode("utf-8"))
        except Exception:
            return

        if msg.get("app") != "aerodrop":
            return

        device_id = str(msg.get("device_id", ""))
        if not device_id or device_id == self.config.device_id:
            return

        msg_type = msg.get("type")
        changed = False

        if msg_type == "goodbye":
            if device_id in self._peers:
                del self._peers[device_id]
                changed = True
        elif msg_type in ("hello", "beacon"):
            peer_ip = addr[0]
            peer_port = int(msg.get("port", 53317))
            peer_name = str(msg.get("name") or peer_ip)[:64]
            os_name = str(msg.get("os") or "Windows")[:32]

            existing = self._peers.get(device_id)
            if (
                existing is None
                or existing.name != peer_name
                or existing.ip != peer_ip
                or existing.port != peer_port
            ):
                changed = True

            self._peers[device_id] = PeerInfo(
                device_id=device_id,
                name=peer_name,
                ip=peer_ip,
                port=peer_port,
                os_name=os_name,
                last_seen=time.time(),
            )
            if msg_type == "hello":
                self._send_packet("beacon")

        if changed:
            asyncio.create_task(self._on_change())

    async def _beacon_loop(self) -> None:
        while self._running:
            if self.config.receiving_mode == "everyone":
                self._send_packet("beacon")
            await asyncio.sleep(BEACON_INTERVAL_SECONDS)

    async def _prune_loop(self) -> None:
        while self._running:
            await asyncio.sleep(2.5)
            now = time.time()
            stale = [
                pid
                for pid, peer in self._peers.items()
                if now - peer.last_seen > PEER_TTL_SECONDS
            ]
            if stale:
                for pid in stale:
                    del self._peers[pid]
                await self._on_change()

    async def _adapter_refresh_loop(self) -> None:
        while self._running:
            await asyncio.sleep(15.0)
            try:
                await asyncio.to_thread(list_network_interfaces, True)
            except Exception:
                pass
