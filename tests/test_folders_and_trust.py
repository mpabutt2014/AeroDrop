"""Tests for AeroDrop v3.0 Recursive Folder Sharing, Trusted Devices, Clipboard Beam & Thumbnails."""

from __future__ import annotations

import io
import tempfile
import zipfile
from pathlib import Path
from urllib.parse import quote

from fastapi.testclient import TestClient
from PIL import Image

from aerodrop.clipboard import ClipboardItem
from aerodrop.config import AppConfig
from aerodrop.server import create_app


def test_folders_trusted_devices_clipboard_and_thumbnails() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        save_dir = root / "saved"
        trust_file = root / "trusted.json"
        parts_dir = root / "parts"

        cfg = AppConfig(
            device_name="TrustPC",
            save_dir=str(save_dir),
            auto_accept_phones=True,
            auto_accept_peers=False,
            pin="445566",
        )
        app = create_app(
            config=cfg,
            http_port=53396,
            enable_discovery=False,
            enable_clipboard=False,
            trust_store_path=trust_file,
            resumable_dir=parts_dir,
        )

        with TestClient(app) as client:
            # 1. Remembered phone (30-day trusted secret) survives PIN regeneration!
            auth = client.post(
                "/api/mobile/auth",
                json={"pin": "445566", "name": "Muzammal iPhone", "remember": True},
            )
            assert auth.status_code == 200
            trusted = auth.json()["trusted"]
            assert trusted["device_id"].startswith("ph_")

            # Regenerate PIN (old session cookies invalidated)
            assert client.post("/api/pin/regenerate").status_code == 200
            assert client.get("/api/mobile/info").status_code == 401

            # Trusted phone reconnects with ZERO QR / PIN!
            reauth = client.post(
                "/api/mobile/auth-trusted",
                json={"device_id": trusted["device_id"], "secret": trusted["secret"]},
            )
            assert reauth.status_code == 200
            assert client.get("/api/mobile/info").status_code == 200

            # Revoking trusted device immediately blocks future trusted logins
            assert client.delete(f"/api/trusted/{trusted['device_id']}").status_code == 200
            assert (
                client.post(
                    "/api/mobile/auth-trusted",
                    json={"device_id": trusted["device_id"], "secret": trusted["secret"]},
                ).status_code
                == 401
            )

            # 2. Recursive folder upload preserving safe subfolders & blocking traversal
            new_pin = client.get("/api/state").json()["pairing"]["pin"]
            assert client.post("/api/mobile/auth", json={"pin": new_pin}).status_code == 200

            # Traversal rejected
            bad_rel = client.post(
                "/api/mobile/upload",
                headers={
                    "X-Filename": "evil.txt",
                    "X-Relative-Path": quote("../../evil.txt", safe=""),
                },
                content=b"nope",
            )
            assert bad_rel.status_code == 422

            # Valid nested folder preserved cleanly under save_dir
            img_buf = io.BytesIO()
            Image.new("RGB", (200, 150), (56, 189, 248)).save(img_buf, format="PNG")
            img_bytes = img_buf.getvalue()

            good_rel = client.post(
                "/api/mobile/upload",
                headers={
                    "X-Filename": "cover.png",
                    "X-Relative-Path": quote("ProjectA/images/cover.png", safe=""),
                },
                content=img_bytes,
            )
            assert good_rel.status_code == 200
            tr = good_rel.json()["transfer"]
            saved_img = Path(tr["saved_path"])
            assert saved_img == save_dir / "ProjectA" / "images" / "cover.png"
            assert tr["has_thumb"] is True

            # 3. Inline JPEG thumbnail endpoint works
            th = client.get(f"/api/transfers/{tr['id']}/thumb")
            assert th.status_code == 200
            assert th.headers["content-type"] == "image/jpeg"
            assert len(th.content) > 100

            # 4. Explorer folder right-click sharing packs folder as ZIP for phones
            folder_src = root / "DesignDocs"
            (folder_src / "sub").mkdir(parents=True)
            (folder_src / "readme.txt").write_text("hello", encoding="utf-8")
            (folder_src / "sub" / "spec.txt").write_text("world", encoding="utf-8")

            r_dir = client.post("/api/desktop/share-local-paths", json={"paths": [str(folder_src)]})
            assert r_dir.status_code == 200 and r_dir.json()["added"] == 1
            sf_id = r_dir.json()["files"][0]["id"]
            dl = client.get(f"/api/mobile/download/{sf_id}")
            assert dl.status_code == 200
            with zipfile.ZipFile(io.BytesIO(dl.content)) as zf:
                assert set(zf.namelist()) == {"DesignDocs/readme.txt", "DesignDocs/sub/spec.txt"}

            # 5. Clipboard Screenshot Beam
            shot_path = root / "shot.png"
            shot_path.write_bytes(img_bytes)
            app.state.clipboard_watcher.latest = ClipboardItem(
                item_id="clip1",
                kind="image",
                timestamp=1.0,
                name="shot.png",
                path=str(shot_path),
                size=len(img_bytes),
            )
            assert client.get("/api/clipboard/preview").status_code == 200
            beam = client.post("/api/clipboard/beam")
            assert beam.status_code == 200 and beam.json()["kind"] == "image"

            # 6. Trusted PC auto-accepts future offers without manual click
            app.state.trust_store.trust_pc("pc-uuid-trusted-1", "Office Laptop")
            offer_resp = client.post(
                "/api/peer/offer",
                json={
                    "sender_id": "pc-uuid-trusted-1",
                    "sender_name": "Office Laptop",
                    "files": [{"name": "a.txt", "size": 5}],
                },
            )
            assert offer_resp.status_code == 200
            assert offer_resp.json()["accepted"] is True

    print("PASS: test_folders_trusted_devices_clipboard_and_thumbnails")


if __name__ == "__main__":
    test_folders_trusted_devices_clipboard_and_thumbnails()
    print("ALL FOLDER & TRUST TESTS PASSED!")
