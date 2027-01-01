"""Comprehensive security and end-to-end verification tests for AeroDrop."""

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
from aerodrop.server import create_app


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_security_and_mobile_flows() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        save_dir = Path(tmp) / "received"
        cfg = AppConfig(
            device_name="AeroTestPC",
            save_dir=str(save_dir),
            auto_accept_phones=True,
            auto_accept_peers=False,
            pin="654321",
        )
        app = create_app(config=cfg, http_port=53392, enable_discovery=False)

        with TestClient(app) as client:
            # 1. Security headers + uncropped responsive QR SVG
            r = client.get("/api/state")
            assert r.status_code == 200
            assert r.headers["X-Content-Type-Options"] == "nosniff"
            assert r.headers["X-Frame-Options"] == "DENY"
            assert r.headers["Cache-Control"] == "no-store"

            state = r.json()
            qr = state["pairing"]["qr_svg"]
            assert "viewBox=" in qr and 'width="' not in qr[:120]

            # 2. Brute-force PIN lockout (5 failures -> 429)
            for i in range(4):
                bad = client.post("/api/mobile/auth", json={"pin": "000000"})
                assert bad.status_code == 401
            locked = client.post("/api/mobile/auth", json={"pin": "000000"})
            assert locked.status_code == 429
            assert int(locked.headers.get("Retry-After", "0")) >= 1

            # Even correct PIN is blocked while IP is locked out
            still_locked = client.post("/api/mobile/auth", json={"pin": "654321"})
            assert still_locked.status_code == 429

            # Clear limiter for valid auth test
            app.state.rate_limiter.record_success("testclient")

            # 3. Valid PIN -> ephemeral 256-bit bearer token exchange
            auth = client.post(
                "/api/mobile/auth", json={"pin": "654321", "name": "Muzammal iPhone"}
            )
            assert auth.status_code == 200
            auth_data = auth.json()
            token = auth_data["token"]
            client_id = auth_data["client_id"]
            assert len(token) >= 32
            assert auth_data["pc_name"] == "AeroTestPC"

            # Raw PIN is rejected on bearer endpoints
            assert client.get("/api/mobile/info?token=654321").status_code == 401
            assert (
                client.get(
                    "/api/mobile/info", headers={"Authorization": f"Bearer {token}"}
                ).status_code
                == 200
            )

            # 4. Streaming upload + SHA-256 verification (mismatch rejected, valid accepted)
            payload = os.urandom(1_100_000)
            payload_sha = _sha256(payload)

            bad_sha = client.post(
                "/api/mobile/upload",
                headers={
                    "Authorization": f"Bearer {token}",
                    "X-Filename": quote("corrupted.bin", safe=""),
                    "X-File-Size": str(len(payload)),
                    "X-Content-SHA256": "0" * 64,
                },
                content=payload,
            )
            assert bad_sha.status_code == 422
            assert not (save_dir / "corrupted.bin").exists()

            good_up = client.post(
                "/api/mobile/upload",
                headers={
                    "Authorization": f"Bearer {token}",
                    "X-Filename": quote("../clip:1?.mp4", safe=""),
                    "X-File-Size": str(len(payload)),
                    "X-Content-SHA256": payload_sha,
                },
                content=payload,
            )
            assert good_up.status_code == 200
            tr = good_up.json()["transfer"]
            assert tr["sha256"] == payload_sha
            assert tr["sha256_verified"] is True
            saved = Path(tr["saved_path"])
            assert saved.parent == save_dir
            assert _sha256(saved.read_bytes()) == payload_sha

            # 5. PC -> Phone shared download + ZIP bundle via token
            doc1 = b"AeroDrop verified payload " * 300
            doc2 = b"\x89PNG\r\n\x1a\n" + os.urandom(2048)
            s1 = client.post(
                "/api/desktop/stage-upload",
                headers={"X-Filename": "a.txt", "X-Target-Type": "phone"},
                content=doc1,
            ).json()["file"]
            client.post(
                "/api/desktop/stage-upload",
                headers={"X-Filename": "b.png", "X-Target-Type": "phone"},
                content=doc2,
            )
            dl1 = client.get(f"/api/mobile/download/{s1['id']}?token={token}")
            assert dl1.status_code == 200 and dl1.content == doc1
            assert dl1.headers.get("X-Content-SHA256") == _sha256(doc1)

            dl_zip = client.get(f"/api/mobile/download-all?token={token}")
            assert dl_zip.status_code == 200
            with zipfile.ZipFile(io.BytesIO(dl_zip.content)) as zf:
                assert set(zf.namelist()) == {"a.txt", "b.png"}

            # 6. Per-device revocation kicks & invalidates token immediately
            rev = client.post(f"/api/phones/{client_id}/revoke")
            assert rev.status_code == 200
            assert (
                client.get(
                    "/api/mobile/info", headers={"Authorization": f"Bearer {token}"}
                ).status_code
                == 401
            )

    print("PASS: test_security_and_mobile_flows")


def test_pc_to_pc_sha256_transfer() -> None:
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

        srv_a = uvicorn.Server(
            uvicorn.Config(app_a, host="127.0.0.1", port=port_a, log_config=None)
        )
        srv_b = uvicorn.Server(
            uvicorn.Config(app_b, host="127.0.0.1", port=port_b, log_config=None)
        )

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
            raw = os.urandom(2_000_000)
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
            print("PASS: test_pc_to_pc_sha256_transfer")
        finally:
            srv_a.should_exit = True
            srv_b.should_exit = True
            t_a.join(timeout=3)
            t_b.join(timeout=3)


if __name__ == "__main__":
    test_security_and_mobile_flows()
    test_pc_to_pc_sha256_transfer()
    print("ALL AERODROP TESTS PASSED!")
