"""Tests for AeroDrop v3.0 Verified Auto-Updater (semver comparison & SHA-256 tamper protection)."""

from __future__ import annotations

import hashlib
import tempfile
from pathlib import Path

from aerodrop.updater import (
    is_newer_version,
    parse_semver,
    parse_sha256sums,
    verify_file_sha256,
)


def test_semver_and_sha256_verification() -> None:
    assert parse_semver("v3.1.2") == (3, 1, 2)
    assert is_newer_version("v3.1.0", "3.0.0") is True
    assert is_newer_version("v3.0.0", "3.0.0") is False
    assert is_newer_version("v2.9.9", "3.0.0") is False

    fake_hash = "a" * 64
    sums_text = f"""
    {fake_hash}  AeroDrop.exe
    {"b" * 64}  AeroDrop.3.0.0.nupkg
    """
    assert parse_sha256sums(sums_text, "AeroDrop.exe") == fake_hash
    assert parse_sha256sums(sums_text, "Missing.exe") is None

    with tempfile.TemporaryDirectory() as tmp:
        fp = Path(tmp) / "AeroDrop.exe"
        data = b"verified release bytes" * 200
        fp.write_bytes(data)
        real_sha = hashlib.sha256(data).hexdigest()
        assert verify_file_sha256(fp, real_sha) is True
        assert verify_file_sha256(fp, "0" * 64) is False

    print("PASS: test_semver_and_sha256_verification")


if __name__ == "__main__":
    test_semver_and_sha256_verification()
    print("ALL UPDATER TESTS PASSED!")
