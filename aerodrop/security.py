"""Hardened security primitives: PIN lockout, peer rate-limiting/blocklist, session tokens, and Firewall setup."""

from __future__ import annotations

import os
import secrets
import subprocess
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set

MAX_PIN_FAILURES = 5
FAILURE_WINDOW_SECONDS = 300.0
LOCKOUT_SECONDS = 60.0
SESSION_TTL_SECONDS = 4 * 3600.0  # 4-hour sliding session
SESSION_COOKIE_NAME = "aerodrop_session"


@dataclass
class DeviceSession:
    token: str
    client_id: str
    name: str
    kind: str
    ip: str
    created_at: float = field(default_factory=time.time)
    last_active: float = field(default_factory=time.time)

    def is_expired(self, now: Optional[float] = None) -> bool:
        t = now if now is not None else time.time()
        return (t - self.last_active) > SESSION_TTL_SECONDS

    def touch(self) -> None:
        self.last_active = time.time()


class PinRateLimiter:
    """Protects pairing PIN endpoints against brute-force guessing per client IP."""

    def __init__(
        self,
        max_failures: int = MAX_PIN_FAILURES,
        window_seconds: float = FAILURE_WINDOW_SECONDS,
        lockout_seconds: float = LOCKOUT_SECONDS,
    ) -> None:
        self.max_failures = max_failures
        self.window_seconds = window_seconds
        self.lockout_seconds = lockout_seconds
        self._failures: Dict[str, List[float]] = {}
        self._locked_until: Dict[str, float] = {}

    def check_locked(self, ip: str) -> int:
        now = time.time()
        until = self._locked_until.get(ip, 0.0)
        if until > now:
            return max(1, int(until - now))
        if ip in self._locked_until:
            del self._locked_until[ip]
        return 0

    def record_failure(self, ip: str) -> int:
        now = time.time()
        recent = [
            ts for ts in self._failures.get(ip, []) if now - ts <= self.window_seconds
        ]
        recent.append(now)
        self._failures[ip] = recent
        if len(recent) >= self.max_failures:
            self._locked_until[ip] = now + self.lockout_seconds
            self._failures[ip] = []
            return int(self.lockout_seconds)
        return 0

    def record_success(self, ip: str) -> None:
        self._failures.pop(ip, None)
        self._locked_until.pop(ip, None)

    def remaining_attempts(self, ip: str) -> int:
        now = time.time()
        recent = [
            ts for ts in self._failures.get(ip, []) if now - ts <= self.window_seconds
        ]
        return max(0, self.max_failures - len(recent))


class PeerGuard:
    """Rate-limits incoming PC-to-PC offers/text drops and maintains an IP blocklist."""

    def __init__(self, max_requests: int = 8, window_seconds: float = 60.0) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._history: Dict[str, List[float]] = {}
        self.blocked_ips: Set[str] = set()

    def is_blocked(self, ip: str) -> bool:
        return ip in self.blocked_ips

    def block_ip(self, ip: str) -> None:
        if ip and ip not in ("127.0.0.1", "::1", "localhost"):
            self.blocked_ips.add(ip)

    def unblock_ip(self, ip: str) -> None:
        self.blocked_ips.discard(ip)

    def check_rate_limit(self, ip: str) -> bool:
        """Return True if allowed, False if rate-limited."""
        now = time.time()
        recent = [ts for ts in self._history.get(ip, []) if now - ts <= self.window_seconds]
        if len(recent) >= self.max_requests:
            self._history[ip] = recent
            return False
        recent.append(now)
        self._history[ip] = recent
        return True


class SessionManager:
    """Issues and validates short-lived, per-device revocable bearer/cookie session tokens."""

    def __init__(self) -> None:
        self._by_token: Dict[str, DeviceSession] = {}
        self._by_client_id: Dict[str, str] = {}

    def create(self, client_id: str, name: str, kind: str, ip: str) -> DeviceSession:
        old_token = self._by_client_id.get(client_id)
        if old_token:
            self._by_token.pop(old_token, None)

        token = secrets.token_urlsafe(32)
        sess = DeviceSession(
            token=token,
            client_id=client_id,
            name=name,
            kind=kind,
            ip=ip,
        )
        self._by_token[token] = sess
        self._by_client_id[client_id] = token
        return sess

    def validate(self, token: Optional[str]) -> Optional[DeviceSession]:
        if not token:
            return None
        sess = self._by_token.get(token.strip())
        if not sess:
            return None
        if sess.is_expired():
            self.revoke_client(sess.client_id)
            return None
        sess.touch()
        return sess

    def revoke_client(self, client_id: str) -> bool:
        token = self._by_client_id.pop(client_id, None)
        if token:
            self._by_token.pop(token, None)
            return True
        return False

    def revoke_all(self) -> int:
        count = len(self._by_token)
        self._by_token.clear()
        self._by_client_id.clear()
        return count

    def active_count(self) -> int:
        now = time.time()
        expired = [t for t, s in self._by_token.items() if s.is_expired(now)]
        for t in expired:
            s = self._by_token.pop(t, None)
            if s:
                self._by_client_id.pop(s.client_id, None)
        return len(self._by_token)


FIREWALL_NETSH_COMMANDS = [
    'netsh advfirewall firewall delete rule name="AeroDrop HTTP (Private)" >$null 2>&1',
    'netsh advfirewall firewall delete rule name="AeroDrop Discovery UDP (Private)" >$null 2>&1',
    'netsh advfirewall firewall delete rule name="AeroDrop Direct Mode (SoftAP)" >$null 2>&1',
    'netsh advfirewall firewall add rule name="AeroDrop HTTP (Private)" dir=in action=allow protocol=TCP localport=53317-53340 profile=private enable=yes',
    'netsh advfirewall firewall add rule name="AeroDrop Discovery UDP (Private)" dir=in action=allow protocol=UDP localport=53318 profile=private enable=yes',
    'netsh advfirewall firewall add rule name="AeroDrop Direct Mode (SoftAP)" dir=in action=allow protocol=TCP localport=53317-53340,80 remoteip=192.168.137.0/24 profile=any enable=yes',
]


def configure_windows_firewall() -> tuple[bool, str]:
    """Prompt Windows UAC once to allow Private LAN + Direct-Mode SoftAP subnet (192.168.137.0/24)."""
    if os.name != "nt":
        return False, "Firewall helper is Windows-only"

    ps_script = "; ".join(FIREWALL_NETSH_COMMANDS)
    try:
        res = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                f"Start-Process powershell -Verb RunAs -Wait -WindowStyle Hidden -ArgumentList '-NoProfile -Command {ps_script}'",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if res.returncode == 0:
            return True, "Windows Firewall rules added for Private Wi-Fi & Direct Mode."
        return False, (res.stderr or "UAC prompt was cancelled.").strip()
    except Exception as exc:
        return False, str(exc)
