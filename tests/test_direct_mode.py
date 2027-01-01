"""Tests for AeroDrop v2.0 Direct Mode (Wi-Fi QR, Captive Portal DNS, and CNA redirect probes)."""

from __future__ import annotations

import socket
import struct

from fastapi.testclient import TestClient

from aerodrop.captive import build_dns_a_response
from aerodrop.config import AppConfig
from aerodrop.direct import (
    DirectModeState,
    build_wifi_qr_payload,
    generate_direct_credentials,
)
from aerodrop.server import create_app


def _make_dns_query(domain: str) -> bytes:
    txid = b"\x12\x34"
    flags = b"\x01\x00"
    counts = struct.pack("!HHHH", 1, 0, 0, 0)
    qname = b"".join(
        bytes([len(part)]) + part.encode("ascii") for part in domain.split(".")
    ) + b"\x00"
    return txid + flags + counts + qname + struct.pack("!HH", 1, 1)


def test_wifi_qr_and_direct_state() -> None:
    ssid, pwd = generate_direct_credentials()
    assert ssid.startswith("DIRECT-AeroDrop-")
    assert len(pwd) == 12

    qr_str = build_wifi_qr_payload("DIRECT-AeroDrop-AB12", "Pass;Word:1")
    assert qr_str == r"WIFI:T:WPA;S:DIRECT-AeroDrop-AB12;P:Pass\;Word\:1;H:false;;"

    st = DirectModeState(active=True, ssid=ssid, password=pwd, ip="192.168.137.1")
    d = st.to_dict(http_port=53317, pin="654321")
    assert d["active"] is True
    assert "viewBox=" in d["wifi_qr_svg"]
    assert "viewBox=" in d["pair_qr_svg"]
    assert d["direct_url"] == "http://192.168.137.1:53317/mobile?pin=654321"
    print("PASS: test_wifi_qr_and_direct_state")


def test_captive_dns_and_http_probes() -> None:
    query = _make_dns_query("captive.apple.com")
    resp = build_dns_a_response(query, "192.168.137.1")
    assert resp is not None
    assert resp[:2] == b"\x12\x34"
    assert resp[-4:] == socket.inet_aton("192.168.137.1")

    cfg = AppConfig(device_name="DirectTestPC", pin="987654")
    app = create_app(config=cfg, http_port=53394, enable_discovery=False)
    with TestClient(app) as client:
        for probe in ("/hotspot-detect.html", "/generate_204", "/connecttest.txt", "/ncsi.txt"):
            r = client.get(probe, follow_redirects=False)
            assert r.status_code == 302
            assert r.headers["location"] == "/mobile?direct=1"
    print("PASS: test_captive_dns_and_http_probes")


if __name__ == "__main__":
    test_wifi_qr_and_direct_state()
    test_captive_dns_and_http_probes()
    print("ALL DIRECT MODE TESTS PASSED!")
