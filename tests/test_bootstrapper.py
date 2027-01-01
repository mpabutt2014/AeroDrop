"""Unit tests for AeroDrop standalone installer/bootstrapper logic."""

from __future__ import annotations

import tempfile
import zipfile
from pathlib import Path

from aerodrop import __version__
from installer import bootstrapper


def test_payload_extraction_and_zip_slip_protection() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        good_zip = root / "payload.zip"
        install_dir = root / "AeroDrop"

        with zipfile.ZipFile(good_zip, "w") as zf:
            zf.writestr("AeroDropApp.exe", b"MZ_FAKE_BINARY")
            zf.writestr("_internal/static/desktop.html", "<html>ok</html>")

        seen_progress = []
        bootstrapper.extract_payload(
            good_zip, install_dir, lambda frac, msg: seen_progress.append((frac, msg))
        )

        assert (install_dir / "AeroDropApp.exe").read_bytes() == b"MZ_FAKE_BINARY"
        assert (install_dir / "_internal" / "static" / "desktop.html").exists()
        assert (install_dir / "version.txt").read_text(encoding="utf-8").strip() == __version__
        assert seen_progress and seen_progress[-1][0] == 1.0

        # Zip-slip traversal must be rejected
        evil_zip = root / "evil.zip"
        with zipfile.ZipFile(evil_zip, "w") as zf:
            zf.writestr("../../escaped.txt", "bad")

        rejected = False
        try:
            bootstrapper.extract_payload(evil_zip, install_dir, lambda *_: None)
        except ValueError:
            rejected = True
        assert rejected, "Expected ValueError for zip-slip entry"

        # Clean uninstall removes the install folder
        bootstrapper.perform_uninstall(target_dir=install_dir)
        assert not install_dir.exists()

    print("PASS: test_payload_extraction_and_zip_slip_protection")


def test_existing_install_detection_and_browser_check() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        fake_pf = Path(tmp) / "ProgramFiles" / "AeroDrop"
        fake_local = Path(tmp) / "LocalAppData" / "AeroDrop"

        orig_pf = bootstrapper.PROGRAM_FILES_DIR
        orig_local = bootstrapper.LOCAL_APP_DIR
        try:
            bootstrapper.PROGRAM_FILES_DIR = fake_pf
            bootstrapper.LOCAL_APP_DIR = fake_local

            # Not installed yet
            assert bootstrapper.find_existing_install() is None

            # Outdated version -> treated as needing upgrade
            fake_pf.mkdir(parents=True)
            (fake_pf / bootstrapper.APP_EXE_NAME).write_bytes(b"old")
            (fake_pf / bootstrapper.VERSION_FILE_NAME).write_text("0.9.0", encoding="utf-8")
            assert bootstrapper.find_existing_install() is None

            # Matching version -> fast path detected!
            (fake_pf / bootstrapper.VERSION_FILE_NAME).write_text(__version__, encoding="utf-8")
            assert bootstrapper.find_existing_install() == fake_pf
        finally:
            bootstrapper.PROGRAM_FILES_DIR = orig_pf
            bootstrapper.LOCAL_APP_DIR = orig_local

    ok, label = bootstrapper.detect_browser_or_runtime()
    assert isinstance(ok, bool) and isinstance(label, str)
    print(f"PASS: test_existing_install_detection_and_browser_check (browser={ok}: {label})")


if __name__ == "__main__":
    test_payload_extraction_and_zip_slip_protection()
    test_existing_install_detection_and_browser_check()
    print("ALL BOOTSTRAPPER TESTS PASSED!")
