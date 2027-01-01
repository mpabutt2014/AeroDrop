"""Tests for AeroDrop v3.0 Resumable Chunked Upload Engine."""

from __future__ import annotations

import hashlib
import os
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

from aerodrop.config import AppConfig
from aerodrop.server import create_app


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_resumable_chunked_interrupt_resume_and_sha_check() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        save_dir = root / "saved"
        parts_dir = root / "parts"
        trust_file = root / "trust.json"

        cfg = AppConfig(
            device_name="ResumablePC",
            save_dir=str(save_dir),
            auto_accept_phones=True,
            pin="112233",
        )
        app = create_app(
            config=cfg,
            http_port=53395,
            enable_discovery=False,
            enable_clipboard=False,
            trust_store_path=trust_file,
            resumable_dir=parts_dir,
        )

        with TestClient(app) as client:
            auth = client.post("/api/mobile/auth", json={"pin": "112233", "name": "iPhone 16"})
            assert auth.status_code == 200

            payload = os.urandom(1_500_000)  # 1.5 MB split into 3 chunks
            expected_sha = _sha256(payload)
            c1, c2, c3 = payload[:500_000], payload[500_000:1_000_000], payload[1_000_000:]

            # 1. Init resumable session
            init = client.post(
                "/api/mobile/upload/init",
                json={"filename": "4k_clip.mov", "size": len(payload), "sha256": expected_sha},
            )
            assert init.status_code == 201
            uid = init.json()["upload_id"]

            # 2. Send chunk 1
            p1 = client.patch(f"/api/mobile/upload/{uid}", headers={"Upload-Offset": "0"}, content=c1)
            assert p1.status_code == 200
            assert int(p1.headers["Upload-Offset"]) == len(c1)

            # 3. Wrong offset must return 409 Conflict
            bad_off = client.patch(f"/api/mobile/upload/{uid}", headers={"Upload-Offset": "0"}, content=c2)
            assert bad_off.status_code == 409

            # 4. Simulate reconnect: query HEAD offset and resume from exact byte
            head = client.head(f"/api/mobile/upload/{uid}")
            assert head.status_code == 200
            resume_offset = int(head.headers["Upload-Offset"])
            assert resume_offset == len(c1)

            # 5. Send chunks 2 and 3
            p2 = client.patch(f"/api/mobile/upload/{uid}", headers={"Upload-Offset": str(resume_offset)}, content=c2)
            assert p2.status_code == 200
            p3 = client.patch(
                f"/api/mobile/upload/{uid}",
                headers={"Upload-Offset": str(len(c1) + len(c2))},
                content=c3,
            )
            assert p3.status_code == 200

            # 6. Complete & verify SHA-256
            comp = client.post(f"/api/mobile/upload/{uid}/complete", json={})
            assert comp.status_code == 200
            tr = comp.json()["transfer"]
            assert tr["sha256"] == expected_sha
            assert tr["sha256_verified"] is True
            saved = Path(tr["saved_path"])
            assert saved.exists() and _sha256(saved.read_bytes()) == expected_sha

            # 7. Tampered SHA-256 must be rejected with 422 and part cleaned up
            init2 = client.post(
                "/api/mobile/upload/init",
                json={"filename": "tampered.bin", "size": 1000, "sha256": "0" * 64},
            )
            uid2 = init2.json()["upload_id"]
            assert client.patch(f"/api/mobile/upload/{uid2}", headers={"Upload-Offset": "0"}, content=b"x" * 1000).status_code == 200
            assert client.post(f"/api/mobile/upload/{uid2}/complete", json={}).status_code == 422
            assert not (save_dir / "tampered.bin").exists()

    print("PASS: test_resumable_chunked_interrupt_resume_and_sha_check")


if __name__ == "__main__":
    test_resumable_chunked_interrupt_resume_and_sha_check()
    print("ALL RESUMABLE TESTS PASSED!")
