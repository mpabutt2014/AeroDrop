"""SHA-256 verified 1-click self-updater via GitHub Releases API."""

from __future__ import annotations

import hashlib
import re
import secrets
import subprocess
import tempfile
from pathlib import Path
from typing import Optional

import httpx

from . import __version__

GITHUB_LATEST_RELEASE_API = "https://api.github.com/repos/mpabutt2014/AeroDrop/releases/latest"


def parse_semver(tag: str) -> tuple[int, int, int]:
    cleaned = (tag or "").strip().lstrip("vV")
    m = re.match(r"^(\d+)(?:\.(\d+))?(?:\.(\d+))?", cleaned)
    if not m:
        return (0, 0, 0)
    return (int(m.group(1)), int(m.group(2) or 0), int(m.group(3) or 0))


def is_newer_version(latest_tag: str, current_version: str = __version__) -> bool:
    return parse_semver(latest_tag) > parse_semver(current_version)


def parse_sha256sums(text: str, target_filename: str = "AeroDrop.exe") -> Optional[str]:
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) >= 2 and parts[-1].lstrip("*").lower() == target_filename.lower():
            digest = parts[0].strip().lower()
            if re.fullmatch(r"[0-9a-f]{64}", digest):
                return digest
    return None


def verify_file_sha256(file_path: Path, expected_sha256: str) -> bool:
    h = hashlib.sha256()
    with open(file_path, "rb") as f:
        while True:
            chunk = f.read(512 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return secrets.compare_digest(h.hexdigest().lower(), expected_sha256.strip().lower())


async def check_for_updates(current_version: str = __version__) -> dict:
    """Query GitHub Releases for a newer version without telemetry."""
    try:
        async with httpx.AsyncClient(
            timeout=8.0,
            headers={"Accept": "application/vnd.github+json", "User-Agent": f"AeroDrop/{current_version}"},
        ) as client:
            r = await client.get(GITHUB_LATEST_RELEASE_API)
            r.raise_for_status()
            data = r.json()

        tag = str(data.get("tag_name", "")).strip()
        html_url = str(data.get("html_url", ""))
        assets = data.get("assets") or []

        exe_url = ""
        sums_url = ""
        for a in assets:
            name = str(a.get("name", ""))
            if name.lower() == "aerodrop.exe":
                exe_url = str(a.get("browser_download_url", ""))
            elif name.lower() == "sha256sums.txt":
                sums_url = str(a.get("browser_download_url", ""))

        newer = is_newer_version(tag, current_version)
        return {
            "ok": True,
            "current_version": current_version,
            "latest_version": tag.lstrip("vV"),
            "update_available": newer and bool(exe_url),
            "release_url": html_url,
            "exe_url": exe_url,
            "sums_url": sums_url,
        }
    except Exception as exc:
        return {
            "ok": False,
            "current_version": current_version,
            "update_available": False,
            "error": str(exc),
        }


async def download_and_launch_update(exe_url: str, sums_url: str) -> dict:
    """Download AeroDrop.exe, verify SHA-256 against SHA256SUMS.txt, and launch --reinstall."""
    if not exe_url or not sums_url:
        return {"ok": False, "error": "Missing verified release download or checksum URL."}

    update_dir = Path(tempfile.gettempdir()) / "aerodrop_update"
    update_dir.mkdir(parents=True, exist_ok=True)
    exe_dest = update_dir / "AeroDrop.exe"

    try:
        async with httpx.AsyncClient(timeout=120.0, follow_redirects=True) as client:
            sums_resp = await client.get(sums_url)
            sums_resp.raise_for_status()
            expected_sha = parse_sha256sums(sums_resp.text, "AeroDrop.exe")
            if not expected_sha:
                return {"ok": False, "error": "SHA256SUMS.txt did not contain AeroDrop.exe hash."}

            async with client.stream("GET", exe_url) as stream:
                stream.raise_for_status()
                with open(exe_dest, "wb") as f:
                    async for chunk in stream.aiter_bytes(512 * 1024):
                        f.write(chunk)

        if not verify_file_sha256(exe_dest, expected_sha):
            exe_dest.unlink(missing_ok=True)
            return {
                "ok": False,
                "error": "SHA-256 verification failed — downloaded file rejected and deleted.",
            }

        subprocess.Popen([str(exe_dest), "--reinstall"])
        return {"ok": True, "verified_sha256": expected_sha, "path": str(exe_dest)}
    except Exception as exc:
        exe_dest.unlink(missing_ok=True)
        return {"ok": False, "error": str(exc)}
