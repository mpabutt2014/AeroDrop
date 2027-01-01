"""Comprehensive v2.0 security, bug-fix, and end-to-end verification tests for AeroDrop."""

from __future__ import annotations

import asyncio
import hashlib
import io
import os
import tempfile
import threading
import time
import zipfile
from pathlib import Path
from urllib.parse import quote

import httpx
import uvicorn
from fastapi.testclient import TestClient

from aerodrop.config import AppConfig, pick_available_port
from aerodrop.security import SESSION_COOKIE_NAME
from aerodrop.server import create_app


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_v2_security_cookies_unicode_and_guards() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        save_dir = Path(tmp) / "received"
        cfg = AppConfig(
            device_name="AeroTestPC",
            save_dir=str(save_dir),
            auto_accept_phones=True,
            auto_accept_peers=False,
            receiving_mode="everyone",
            pin="654321",
        )
        app = create_app(config=cfg, http_port=53392, enable_discovery=False)

        with TestClient(app) as client:
            # 1. Security headers + uncropped QR SVG
            r = client.get("/api/state")
            assert r.status_code == 200
            assert r.headers["X-Content-Type-Options"] == "nosniff"
            assert r.headers["X-Frame-Options"] == "DENY"
            assert r.headers["Cache-Control"] == "no-store"
            qr = r.json()["pairing"]["qr_svg"]
            assert "viewBox=" in qr and 'width="' not in qr[:120]

            # 2. Brute-force PIN lockout (5 failures -> 429)
            for _ in range(4):
                assert client.post("/api/mobile/auth", json={"pin": "000000"}).status_code == 401
            locked = client.post("/api/mobile/auth", json={"pin": "000000"})
            assert locked.status_code == 429
            assert client.post("/api/mobile/auth", json={"pin": "654321"}).status_code == 429
            app.state.rate_limiter.record_success("testclient")

            # 3. Valid PIN -> sets HttpOnly cookie + returns token
            auth = client.post(
                "/api/mobile/auth", json={"pin": "654321", "name": "Muzammal iPhone"}
            )
            assert auth.status_code == 200
            assert SESSION_COOKIE_NAME in auth.cookies
            token = auth.json()["token"]
            client_id = auth.json()["client_id"]

            # Cookie works with ZERO token in header or query string!
            assert client.get("/api/mobile/info").status_code == 200

            # 4. Malformed X-File-Size returns clean 400 (not 500)
            bad_hdr = client.post(
                "/api/mobile/upload",
                headers={"X-Filename": "test.bin", "X-File-Size": "not_a_number"},
                content=b"abc",
            )
            assert bad_hdr.status_code == 400

            # 5. Honest E2E SHA-256 verification (verified=False when omitted, True when matched, 422 on mismatch)
            payload = os.urandom(600_000)
            payload_sha = _sha256(payload)

            no_sha_up = client.post(
                "/api/mobile/upload",
                headers={"X-Filename": "nohash.bin", "X-File-Size": str(len(payload))},
                content=payload,
            )
            assert no_sha_up.status_code == 200
            assert no_sha_up.json()["transfer"]["sha256"] == payload_sha
            assert no_sha_up.json()["transfer"]["sha256_verified"] is False

            bad_sha = client.post(
                "/api/mobile/upload",
                headers={
                    "X-Filename": "corrupt.bin",
                    "X-File-Size": str(len(payload)),
                    "X-Content-SHA256": "0" * 64,
                },
                content=payload,
            )
            assert bad_sha.status_code == 422

            e2e_up = client.post(
                "/api/mobile/upload",
                headers={
                    "X-Filename": quote("../clip:1?.mp4", safe=""),
                    "X-File-Size": str(len(payload)),
                    "X-Content-SHA256": payload_sha,
                },
                content=payload,
            )
            assert e2e_up.status_code == 200
            assert e2e_up.json()["transfer"]["sha256_verified"] is True

            # 6. Unicode / Emoji filename download (RFC 5987 Content-Disposition, zero 500!) + disk-backed ZIP
            unicode_name = "سلام_photo_🚀.txt"
            doc1 = "AeroDrop Unicode Test Content".encode("utf-8") * 100
            doc2 = b"\x89PNG\r\n\x1a\n" + os.urandom(2048)

            s1 = client.post(
                "/api/desktop/stage-upload",
                headers={"X-Filename": quote(unicode_name, safe=""), "X-Target-Type": "phone"},
                content=doc1,
            ).json()["file"]
            client.post(
                "/api/desktop/stage-upload",
                headers={"X-Filename": "photo.png", "X-Target-Type": "phone"},
                content=doc2,
            )

            # Download using ONLY HttpOnly cookie (no ?token= in URL!)
            dl1 = client.get(f"/api/mobile/download/{s1['id']}")
            assert dl1.status_code == 200
            assert dl1.content == doc1
            assert "filename*=UTF-8''" in dl1.headers["content-disposition"]

            dl_zip = client.get("/api/mobile/download-all")
            assert dl_zip.status_code == 200
            with zipfile.ZipFile(io.BytesIO(dl_zip.content)) as zf:
                assert len(zf.namelist()) == 2

            # 7. Receiving Mode ("paired_only" / "off") & Peer Rate Limiting / Blocklist
            client.post("/api/settings", json={"receiving_mode": "paired_only"})
            assert (
                client.post(
                    "/api/peer/text", json={"sender_name": "StrangerPC", "text": "spam"}
                ).status_code
                == 403
            )
            client.post("/api/settings", json={"receiving_mode": "everyone"})
            client.post("/api/peers/block", json={"ip": "10.99.99.99"})
            assert app.state.peer_guard.is_blocked("10.99.99.99")
            client.post("/api/peers/unblock", json={"ip": "10.99.99.99"})
            assert not app.state.peer_guard.is_blocked("10.99.99.99")

            # 8. Explorer right-click zero-copy local path sharing
            local_doc = Path(tmp) / "explorer_file.txt"
            local_doc.write_text("Right-clicked from Explorer!", encoding="utf-8")
            r_share = client.post(
                "/api/desktop/share-local-paths", json={"paths": [str(local_doc)]}
            )
            assert r_share.status_code == 200 and r_share.json()["added"] == 1

            # 9. Revoking device immediately invalidates cookie & bearer token
            assert client.post(f"/api/phones/{client_id}/revoke").status_code == 200
            assert client.get("/api/mobile/info").status_code == 401
            assert (
                client.get(
                    "/api/mobile/info", headers={"Authorization": f"Bearer {token}"}
                ).status_code
                == 401
            )

    print("PASS: test_v2_security_cookies_unicode_and_guards")


def test_pc_to_pc_sha256_and_offer_cleanup() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        dir_a = Path(tmp) / "a"
        dir_b = Path(tmp) / "b"
        dir_a.mkdir()
        dir_b.mkdir()

        port_a = pick_available_port(53430)
        port_b = pick_available_port(port_a + 1)

        cfg_a = AppConfig(device_name="Aero-A", save_dir=str(dir_a), pin="111111")
        cfg_b = AppConfig(device_name="Aero-B", save_dir=str(dir_b), pin="222222")

        app_a = create_app(config=cfg_a, http_port=port_a, enable_discovery=False)
        app_b = create_app(config=cfg_b, http_port=port_b, enable_discovery=False)

        srv_a = uvicorn.Server(uvicorn.Config(app_a, host="127.0.0.1", port=port_a, log_config=None))
        srv_b = uvicorn.Server(uvicorn.Config(app_b, host="127.0.0.1", port=port_b, log_config=None))

        t_a = threading.Thread(target=srv_a.run, daemon=True)
        t_b = threading.Thread(target=srv_b.run, daemon=True)
        t_a.start()
        t_b.start()

        try:
            for p in (port_a, port_b):
                for _ in range(40):
                    try:
                        if httpx.get(f"http://127.0.0.1:{p}/api/health", timeout=0.5).status_code == 200:
                            break
                    except Exception:
                        time.sleep(0.1)

            sample = dir_a / "verified_video.bin"
            raw = os.urandom(1_500_000)
            sample.write_bytes(raw)

            async def run_xfer():
                send_task = asyncio.create_task(
                    app_a.state.transfers.send_files_to_peer(
                        "127.0.0.1", port_b, "Aero-B", [(sample, "verified_video.bin", False)]
                    )
                )
                offer_id = None
                async with httpx.AsyncClient() as hc:
                    for _ in range(30):
                        st = (await hc.get(f"http://127.0.0.1:{port_b}/api/state")).json()
                        if st["pending_offers"]:
                            offer_id = st["pending_offers"][0]["id"]
                            break
                        await asyncio.sleep(0.1)
                    assert offer_id is not None
                    assert (
                        await hc.post(f"http://127.0.0.1:{port_b}/api/offers/{offer_id}/accept")
                    ).status_code == 200

                res = await send_task
                assert res["accepted"] is True

            asyncio.run(run_xfer())
            received = dir_b / "verified_video.bin"
            assert received.exists()
            assert _sha256(received.read_bytes()) == _sha256(raw)
            # Offer token must be automatically consumed & cleaned up after transfer finishes!
            assert len(app_b.state.transfers.accepted_offers) == 0
            print("PASS: test_pc_to_pc_sha256_and_offer_cleanup")
        finally:
            srv_a.should_exit = True
            srv_b.should_exit = True
            t_a.join(timeout=3)
            t_b.join(timeout=3)


if __name__ == "__main__":
    test_v2_security_cookies_unicode_and_guards()
    test_pc_to_pc_sha256_and_offer_cleanup()
    print("ALL AERODROP V2 TESTS PASSED!")
