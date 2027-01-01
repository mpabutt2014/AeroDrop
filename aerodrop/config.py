"""Configuration, PyInstaller resource resolver, and locale-independent cached Windows LAN discovery."""

from __future__ import annotations

import json
import os
import random
import socket
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import List, Optional

DEFAULT_PORT = 53317
DISCOVERY_PORT = 53318
MULTICAST_GROUP = "239.255.77.78"

CONFIG_DIR = Path.home() / ".aerodrop"
CONFIG_FILE = CONFIG_DIR / "config.json"
INSTANCE_FILE = CONFIG_DIR / "instance.json"

VIRTUAL_ADAPTER_KEYWORDS = (
    "vethernet",
    "wsl",
    "hyper-v",
    "virtualbox",
    "vmware",
    "tailscale",
    "zerotier",
    "nordlynx",
    "wireguard",
    "openvpn",
    "tap-windows",
    "bluetooth",
    "teredo",
    "isatap",
    "loopback",
)

_ADAPTER_CACHE_LOCK = threading.Lock()
_ADAPTER_CACHE: List[dict] = []
_ADAPTER_CACHE_TS: float = 0.0
_ADAPTER_CACHE_TTL = 15.0


def resource_path(relative: str) -> Path:
    """Resolve bundled resource paths cleanly in both source and PyInstaller builds."""
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
    return base / relative


def default_save_dir() -> str:
    downloads = Path.home() / "Downloads" / "AeroDrop"
    downloads.mkdir(parents=True, exist_ok=True)
    return str(downloads)


def generate_pin() -> str:
    return f"{random.SystemRandom().randint(0, 999999):06d}"


def get_primary_ip() -> str:
    """Detect the outbound LAN IPv4 address used for default routing."""
    for target in (("1.1.1.1", 80), ("8.8.8.8", 80), ("192.168.1.1", 80)):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.settimeout(0.25)
            sock.connect(target)
            ip = sock.getsockname()[0]
            if ip and not ip.startswith("127.") and not ip.startswith("169.254."):
                return ip
        except OSError:
            continue
        finally:
            sock.close()
    try:
        ip = socket.gethostbyname(socket.gethostname())
        if ip and not ip.startswith("127.") and not ip.startswith("169.254."):
            return ip
    except OSError:
        pass
    return "127.0.0.1"


def _is_virtual_adapter(name: str) -> bool:
    low = (name or "").lower()
    return any(k in low for k in VIRTUAL_ADAPTER_KEYWORDS)


def _query_windows_adapters() -> List[dict]:
    """Locale-independent Windows IPv4 adapter discovery via PowerShell Get-NetIPAddress."""
    ps_cmd = (
        "Get-NetIPAddress -AddressFamily IPv4 | "
        "Where-Object { $_.IPAddress -notlike '127.*' -and $_.IPAddress -notlike '169.254.*' } | "
        "Select-Object InterfaceAlias,IPAddress | ConvertTo-Json -Compress"
    )
    out = subprocess.check_output(
        ["powershell", "-NoProfile", "-Command", ps_cmd],
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=5,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).strip()
    if not out:
        return []
    parsed = json.loads(out)
    if isinstance(parsed, dict):
        parsed = [parsed]
    results: List[dict] = []
    seen: set[str] = set()
    for row in parsed:
        ip = str(row.get("IPAddress", "")).strip()
        alias = str(row.get("InterfaceAlias", "Network")).strip()
        if not ip or ip in seen:
            continue
        seen.add(ip)
        results.append(
            {
                "name": alias,
                "ip": ip,
                "virtual": _is_virtual_adapter(alias),
                "direct": ip.startswith("192.168.137."),
            }
        )
    return results


def list_network_interfaces(force_refresh: bool = False) -> List[dict]:
    """Return active IPv4 network adapters (cached to avoid blocking the event loop)."""
    global _ADAPTER_CACHE, _ADAPTER_CACHE_TS
    now = time.monotonic()
    with _ADAPTER_CACHE_LOCK:
        if not force_refresh and _ADAPTER_CACHE and (now - _ADAPTER_CACHE_TS < _ADAPTER_CACHE_TTL):
            return list(_ADAPTER_CACHE)

    primary = get_primary_ip()
    interfaces: List[dict] = []
    seen_ips: set[str] = set()

    if os.name == "nt":
        try:
            for item in _query_windows_adapters():
                ip = item["ip"]
                if ip not in seen_ips:
                    seen_ips.add(ip)
                    interfaces.append(
                        {
                            "name": item["name"],
                            "ip": ip,
                            "primary": ip == primary,
                            "virtual": item["virtual"],
                            "direct": item["direct"],
                        }
                    )
        except Exception:
            pass

    if primary and primary != "127.0.0.1" and primary not in seen_ips:
        interfaces.insert(
            0,
            {
                "name": "Primary LAN",
                "ip": primary,
                "primary": True,
                "virtual": False,
                "direct": primary.startswith("192.168.137."),
            },
        )

    if not interfaces:
        interfaces.append(
            {
                "name": "Localhost (Offline)",
                "ip": "127.0.0.1",
                "primary": True,
                "virtual": False,
                "direct": False,
            }
        )

    # Sort order: physical primary LAN first, then other physical adapters, then Direct SoftAP, then virtual
    interfaces.sort(
        key=lambda item: (
            item.get("virtual", False),
            not item.get("primary", False),
            item.get("direct", False),
            item["name"].lower(),
        )
    )

    with _ADAPTER_CACHE_LOCK:
        _ADAPTER_CACHE = list(interfaces)
        _ADAPTER_CACHE_TS = time.monotonic()

    return interfaces


def pick_available_port(preferred: int = DEFAULT_PORT) -> int:
    """Return preferred port if available, otherwise pick a nearby free port."""
    for port in [preferred, *range(preferred + 1, preferred + 25)]:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("0.0.0.0", port))
                return port
            except OSError:
                continue
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("0.0.0.0", 0))
        return s.getsockname()[1]


@dataclass
class AppConfig:
    device_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    device_name: str = field(default_factory=socket.gethostname)
    save_dir: str = field(default_factory=default_save_dir)
    auto_accept_phones: bool = True
    auto_accept_peers: bool = False
    receiving_mode: str = "everyone"  # "everyone" | "paired_only" | "off"
    sound_enabled: bool = True
    tray_enabled: bool = True
    clipboard_sync_enabled: bool = False
    theme: str = "dark"  # "dark" | "light"
    preferred_ip: str = ""
    port: int = DEFAULT_PORT
    pin: str = field(default_factory=generate_pin)

    def active_ip(self, force_refresh: bool = False) -> str:
        adapters = list_network_interfaces(force_refresh=force_refresh)
        valid_ips = {a["ip"] for a in adapters}
        if self.preferred_ip and self.preferred_ip in valid_ips:
            return self.preferred_ip
        return adapters[0]["ip"] if adapters else "127.0.0.1"

    def cached_active_ip(self) -> str:
        """Non-blocking cached IP lookup safe for hot asyncio loops."""
        with _ADAPTER_CACHE_LOCK:
            if _ADAPTER_CACHE:
                if self.preferred_ip and any(a["ip"] == self.preferred_ip for a in _ADAPTER_CACHE):
                    return self.preferred_ip
                return _ADAPTER_CACHE[0]["ip"]
        return "127.0.0.1"

    def ensure_save_dir(self) -> Path:
        path = Path(self.save_dir)
        path.mkdir(parents=True, exist_ok=True)
        return path

    def save(self) -> None:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        data = asdict(self)
        data.pop("pin", None)
        CONFIG_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")

    @classmethod
    def load(cls) -> "AppConfig":
        if CONFIG_FILE.exists():
            try:
                raw = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
                rec_mode = raw.get("receiving_mode", "everyone")
                if rec_mode not in ("everyone", "paired_only", "off"):
                    rec_mode = "everyone"
                cfg = cls(
                    device_id=raw.get("device_id") or str(uuid.uuid4()),
                    device_name=raw.get("device_name") or socket.gethostname(),
                    save_dir=raw.get("save_dir") or default_save_dir(),
                    auto_accept_phones=bool(raw.get("auto_accept_phones", True)),
                    auto_accept_peers=bool(raw.get("auto_accept_peers", False)),
                    receiving_mode=rec_mode,
                    sound_enabled=bool(raw.get("sound_enabled", True)),
                    tray_enabled=bool(raw.get("tray_enabled", True)),
                    clipboard_sync_enabled=bool(raw.get("clipboard_sync_enabled", False)),
                    theme=raw.get("theme") if raw.get("theme") in ("dark", "light") else "dark",
                    preferred_ip=raw.get("preferred_ip", ""),
                    port=int(raw.get("port", DEFAULT_PORT)),
                    pin=generate_pin(),
                )
                cfg.ensure_save_dir()
                return cfg
            except Exception:
                pass
        cfg = cls()
        cfg.ensure_save_dir()
        cfg.save()
        return cfg
