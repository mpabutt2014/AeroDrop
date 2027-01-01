"""Persistent revocable Trusted Devices store for phones (30-day remember) and known PCs."""

from __future__ import annotations

import json
import secrets
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from .config import CONFIG_DIR

TRUST_FILE = CONFIG_DIR / "trusted_devices.json"
PHONE_TRUST_TTL_SECONDS = 30 * 24 * 3600.0  # 30 days


@dataclass
class TrustedDevice:
    device_id: str
    name: str
    kind: str  # "iphone" | "android" | "phone" | "pc"
    secret: str
    created_at: float = field(default_factory=time.time)
    expires_at: Optional[float] = None  # None for permanent PC trust
    last_used: float = field(default_factory=time.time)

    def is_expired(self, now: Optional[float] = None) -> bool:
        if self.expires_at is None:
            return False
        t = now if now is not None else time.time()
        return t > self.expires_at

    def public_dict(self) -> dict:
        return {
            "device_id": self.device_id,
            "name": self.name,
            "kind": self.kind,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "last_used": self.last_used,
        }


class TrustedDeviceStore:
    """Manages persistent revocable trust records for phones and nearby PCs."""

    def __init__(self, store_path: Optional[Path] = None) -> None:
        self.store_path = store_path or TRUST_FILE
        self._devices: Dict[str, TrustedDevice] = {}
        self._load()

    def _load(self) -> None:
        if not self.store_path.exists():
            return
        try:
            raw = json.loads(self.store_path.read_text(encoding="utf-8"))
            now = time.time()
            for item in raw.get("devices", []):
                dev = TrustedDevice(**item)
                if not dev.is_expired(now):
                    self._devices[dev.device_id] = dev
        except Exception:
            self._devices = {}

    def _save(self) -> None:
        self.store_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"devices": [asdict(d) for d in self._devices.values()]}
        self.store_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    def trust_phone(self, name: str, kind: str) -> TrustedDevice:
        dev_id = f"ph_{secrets.token_hex(8)}"
        secret = secrets.token_urlsafe(32)
        now = time.time()
        dev = TrustedDevice(
            device_id=dev_id,
            name=name[:48],
            kind=kind[:16],
            secret=secret,
            created_at=now,
            expires_at=now + PHONE_TRUST_TTL_SECONDS,
            last_used=now,
        )
        self._devices[dev_id] = dev
        self._save()
        return dev

    def trust_pc(self, peer_device_id: str, name: str) -> TrustedDevice:
        now = time.time()
        existing = self._devices.get(peer_device_id)
        secret = existing.secret if existing else secrets.token_urlsafe(24)
        dev = TrustedDevice(
            device_id=peer_device_id,
            name=name[:48],
            kind="pc",
            secret=secret,
            created_at=existing.created_at if existing else now,
            expires_at=None,
            last_used=now,
        )
        self._devices[peer_device_id] = dev
        self._save()
        return dev

    def verify_phone(self, device_id: str, secret: str) -> Optional[TrustedDevice]:
        dev = self._devices.get(device_id)
        if not dev or dev.kind == "pc":
            return None
        if dev.is_expired():
            self.revoke(device_id)
            return None
        if not secrets.compare_digest(dev.secret, secret or ""):
            return None
        dev.last_used = time.time()
        self._save()
        return dev

    def is_trusted_pc(self, peer_device_id: str) -> bool:
        dev = self._devices.get(peer_device_id)
        if dev and dev.kind == "pc" and not dev.is_expired():
            dev.last_used = time.time()
            self._save()
            return True
        return False

    def revoke(self, device_id: str) -> bool:
        if device_id in self._devices:
            del self._devices[device_id]
            self._save()
            return True
        return False

    def list_public(self) -> List[dict]:
        now = time.time()
        expired = [did for did, d in self._devices.items() if d.is_expired(now)]
        for did in expired:
            del self._devices[did]
        if expired:
            self._save()
        return [
            d.public_dict()
            for d in sorted(self._devices.values(), key=lambda x: x.last_used, reverse=True)
        ]
