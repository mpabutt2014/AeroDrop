"""AeroDrop Direct Mode — Zero-Wi-Fi Offline Transfer via Windows Wi-Fi Direct Legacy SoftAP."""

from __future__ import annotations

import asyncio
import base64
import os
import secrets
import string
import subprocess
from dataclasses import dataclass
from typing import Optional

from .qr import make_qr_svg

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
DEFAULT_SOFTAP_IP = "192.168.137.1"


def _escape_wifi_qr(value: str) -> str:
    """Escape special characters per ZXing / Apple Camera WIFI: QR specification."""
    for ch in ("\\", ";", ",", ":", '"'):
        value = value.replace(ch, f"\\{ch}")
    return value


def build_wifi_qr_payload(ssid: str, password: str) -> str:
    """Build standard Wi-Fi Join QR string recognized natively by iPhone & Android Cameras."""
    return f"WIFI:T:WPA;S:{_escape_wifi_qr(ssid)};P:{_escape_wifi_qr(password)};H:false;;"


def generate_direct_credentials() -> tuple[str, str]:
    rng = secrets.SystemRandom()
    suffix = "".join(rng.choices(string.ascii_uppercase + string.digits, k=4))
    ssid = f"DIRECT-AeroDrop-{suffix}"
    alphabet = string.ascii_letters + string.digits
    password = "".join(rng.choices(alphabet, k=12))
    return ssid, password


@dataclass
class DirectModeState:
    active: bool = False
    ssid: str = ""
    password: str = ""
    ip: str = DEFAULT_SOFTAP_IP
    captive_dns_active: bool = False
    error: Optional[str] = None

    def to_dict(self, http_port: int, pin: str) -> dict:
        wifi_qr_svg = ""
        pair_qr_svg = ""
        direct_url = ""
        manual_url = ""
        if self.active and self.ssid and self.password:
            wifi_qr_svg = make_qr_svg(build_wifi_qr_payload(self.ssid, self.password))
            direct_url = f"http://{self.ip}:{http_port}/mobile?pin={pin}"
            manual_url = f"http://{self.ip}:{http_port}/mobile"
            pair_qr_svg = make_qr_svg(direct_url)
        return {
            "active": self.active,
            "ssid": self.ssid,
            "password": self.password,
            "ip": self.ip,
            "direct_url": direct_url,
            "manual_url": manual_url,
            "wifi_qr_svg": wifi_qr_svg,
            "pair_qr_svg": pair_qr_svg,
            "captive_dns_active": self.captive_dns_active,
            "error": self.error,
        }


class DirectModeManager:
    """Controls a local Windows Wi-Fi Direct Legacy SoftAP (works 100% offline with zero router)."""

    def __init__(self) -> None:
        self.state = DirectModeState()
        self._proc: Optional[subprocess.Popen] = None
        self._lock = asyncio.Lock()

    def _build_ps_script(self, ssid: str, password: str) -> str:
        return f"""
$ErrorActionPreference = 'Stop'
[Windows.Devices.WiFiDirect.WiFiDirectAdvertisementPublisher,Windows.Devices.WiFiDirect,ContentType=WindowsRuntime] | Out-Null
$pub = New-Object Windows.Devices.WiFiDirect.WiFiDirectAdvertisementPublisher
$pub.Advertisement.IsAutonomousGroupOwnerEnabled = $true
$pub.Advertisement.LegacySettings.IsEnabled = $true
$pub.Advertisement.LegacySettings.Ssid = '{ssid}'
$pub.Advertisement.LegacySettings.Passphrase.Password = '{password}'
$pub.Start()
Start-Sleep -Milliseconds 1300
if ($pub.Status -ne [Windows.Devices.WiFiDirect.WiFiDirectAdvertisementPublisherStatus]::Started) {{
    Write-Output ("ERROR:" + $pub.Status)
    exit 1
}}
$ip = "{DEFAULT_SOFTAP_IP}"
$found = Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
    Where-Object {{ $_.IPAddress -like '192.168.137.*' }} |
    Select-Object -First 1 -ExpandProperty IPAddress
if ($found) {{ $ip = $found }}
Write-Output ("READY:" + $ip)
[Console]::Out.Flush()
try {{
    while ($true) {{
        $line = [Console]::In.ReadLine()
        if ($null -eq $line -or $line -eq 'STOP') {{ break }}
    }}
}} finally {{
    $pub.Stop()
}}
"""

    async def start(self) -> DirectModeState:
        async with self._lock:
            if self.state.active and self._proc and self._proc.poll() is None:
                return self.state

            if os.name != "nt":
                self.state = DirectModeState(
                    active=False, error="Direct Mode requires Windows 10/11."
                )
                return self.state

            ssid, password = generate_direct_credentials()
            ps = self._build_ps_script(ssid, password)
            encoded = base64.b64encode(ps.encode("utf-16le")).decode("ascii")

            try:
                proc = subprocess.Popen(
                    ["powershell", "-NoProfile", "-EncodedCommand", encoded],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    creationflags=CREATE_NO_WINDOW,
                )
            except Exception as exc:
                self.state = DirectModeState(active=False, error=str(exc))
                return self.state

            def _read_ready() -> tuple[bool, str]:
                assert proc.stdout is not None
                line = proc.stdout.readline().strip()
                if line.startswith("READY:"):
                    return True, line.split(":", 1)[1].strip() or DEFAULT_SOFTAP_IP
                err = line
                if not err and proc.stderr:
                    err = proc.stderr.read().strip()
                return False, err or "Wi-Fi Direct SoftAP failed to start"

            try:
                ok, info = await asyncio.wait_for(
                    asyncio.to_thread(_read_ready), timeout=12.0
                )
            except asyncio.TimeoutError:
                proc.kill()
                self.state = DirectModeState(
                    active=False,
                    error="Timed out starting Wi-Fi Direct SoftAP. Ensure Wi-Fi is turned ON.",
                )
                return self.state

            if not ok:
                proc.kill()
                self.state = DirectModeState(active=False, error=info[:240])
                return self.state

            self._proc = proc
            self.state = DirectModeState(
                active=True,
                ssid=ssid,
                password=password,
                ip=info,
                error=None,
            )
            return self.state

    async def stop(self) -> DirectModeState:
        async with self._lock:
            proc = self._proc
            self._proc = None
            if proc and proc.poll() is None:
                try:
                    if proc.stdin:
                        proc.stdin.write("STOP\n")
                        proc.stdin.flush()
                    await asyncio.to_thread(proc.wait, 4)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            self.state = DirectModeState(active=False)
            return self.state
