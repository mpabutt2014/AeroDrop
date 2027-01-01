"""Configuration, PyInstaller resource resolver, and Windows LAN adapter discovery."""

from __future__ import annotations

import json
import os
import random
import re
import socket
import subprocess
import sys
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import List

DEFAULT_PORT = 53317
DISCOVERY_PORT = 53318
MULTICAST_GROUP = "239.255.77.78"

CONFIG_DIR = Path.home() / ".aerodrop"
CONFIG_FILE = CONFIG_DIR / "config.json"


def resource_path(relative: str) -> Path:
    """Resolve bundled resource paths cleanly in both source and PyInstaller --onefile builds."""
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
            sock.settimeout(0.3)
            sock.connect(target)
            ip = sock.getsockname()[0]
            if ip and not ip.startswith("127."):
                return ip
        except OSError:
            continue
        finally:
            sock.close()
    try:
        ip = socket.gethostbyname(socket.gethostname())
        if ip and not ip.startswith("127."):
            return ip
    except OSError:
        pass
    return "127.0.0.1"


def list_network_interfaces() -> List[dict]:
    """Return active IPv4 network adapters on Windows with friendly names."""
    primary = get_primary_ip()
    interfaces: List[dict] = []
    seen_ips: set[str] = set()

    if os.name == "nt":
        try:
            output = subprocess.check_output(
                ["ipconfig"],
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            current_adapter = "Network"
            for raw_line in output.splitlines():
                line = raw_line.rstrip()
                if line and not line.startswith(" ") and line.endswith(":"):
                    current_adapter = line[:-1].strip()
                    for prefix in (
                        "Wireless LAN adapter ",
                        "Ethernet adapter ",
                        "Unknown adapter ",
                    ):
                        if current_adapter.startswith(prefix):
                            current_adapter = current_adapter[len(prefix) :]
                            break
                elif "IPv4 Address" in line or "IPv4-Adresse" in line:
                    m = re.search(r"(\d{1,3}(?:\.\d{1,3}){3})", line)
                    if m:
                        ip = m.group(1)
                        if ip.startswith("127.") or ip.startswith("169.254."):
                            continue
                        if ip not in seen_ips:
                            seen_ips.add(ip)
                            interfaces.append(
                                {
                                    "name": current_adapter,
                                    "ip": ip,
                                    "primary": ip == primary,
                                }
                            )
        except Exception:
            pass

    if primary and primary != "127.0.0.1" and primary not in seen_ips:
        interfaces.insert(0, {"name": "Primary LAN", "ip": primary, "primary": True})

    if not interfaces:
        interfaces.append({"name": "Localhost", "ip": "127.0.0.1", "primary": True})

    interfaces.sort(key=lambda item: (not item["primary"], item["name"]))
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
    sound_enabled: bool = True
    theme: str = "dark"  # "dark" | "light"
    preferred_ip: str = ""
    port: int = DEFAULT_PORT
    pin: str = field(default_factory=generate_pin)

    def active_ip(self) -> str:
        adapters = list_network_interfaces()
        valid_ips = {a["ip"] for a in adapters}
        if self.preferred_ip and self.preferred_ip in valid_ips:
            return self.preferred_ip
        return adapters[0]["ip"] if adapters else "127.0.0.1"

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
                cfg = cls(
                    device_id=raw.get("device_id") or str(uuid.uuid4()),
                    device_name=raw.get("device_name") or socket.gethostname(),
                    save_dir=raw.get("save_dir") or default_save_dir(),
                    auto_accept_phones=bool(raw.get("auto_accept_phones", True)),
                    auto_accept_peers=bool(raw.get("auto_accept_peers", False)),
                    sound_enabled=bool(raw.get("sound_enabled", True)),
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
