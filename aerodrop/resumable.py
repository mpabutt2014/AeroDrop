"""Resumable chunked upload engine (TUS-inspired offset journal + SHA-256 verification + orphan cleanup)."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import shutil
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, Optional

import aiofiles

from .config import CONFIG_DIR
from .transfers import (
    DISK_SAFETY_MARGIN_BYTES,
    InsufficientStorageError,
    sanitize_filename,
    unique_destination,
)

PARTS_DIR = CONFIG_DIR / "incoming_parts"
DEFAULT_CHUNK_SIZE = 2 * 1024 * 1024  # 2 MB chunks
ORPHAN_TTL_SECONDS = 24 * 3600.0


@dataclass
class ResumableUpload:
    upload_id: str
    filename: str
    total_size: int
    offset: int
    peer_name: str
    peer_kind: str
    client_id: str
    transfer_id: str
    expected_sha256: Optional[str] = None
    relative_path: Optional[str] = None
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    def part_path(self, base_dir: Path) -> Path:
        return base_dir / f"{self.upload_id}.part"

    def meta_path(self, base_dir: Path) -> Path:
        return base_dir / f"{self.upload_id}.meta.json"


class ResumableUploadManager:
    """Manages multi-GB resumable chunked uploads with persisted byte offsets."""

    def __init__(self, parts_dir: Optional[Path] = None) -> None:
        self.parts_dir = parts_dir or PARTS_DIR
        self.parts_dir.mkdir(parents=True, exist_ok=True)
        self._uploads: Dict[str, ResumableUpload] = {}
        self._load_existing()
        self.prune_orphans()

    def _load_existing(self) -> None:
        for meta_file in self.parts_dir.glob("*.meta.json"):
            try:
                raw = json.loads(meta_file.read_text(encoding="utf-8"))
                up = ResumableUpload(**raw)
                part = up.part_path(self.parts_dir)
                if part.exists():
                    up.offset = part.stat().st_size
                    self._uploads[up.upload_id] = up
                else:
                    meta_file.unlink(missing_ok=True)
            except Exception:
                meta_file.unlink(missing_ok=True)

    def _save_meta(self, up: ResumableUpload) -> None:
        up.updated_at = time.time()
        up.meta_path(self.parts_dir).write_text(
            json.dumps(asdict(up)), encoding="utf-8"
        )

    def prune_orphans(self) -> int:
        now = time.time()
        removed = 0
        for uid, up in list(self._uploads.items()):
            if (now - up.updated_at) > ORPHAN_TTL_SECONDS:
                self.abort(uid)
                removed += 1
        return removed

    def init_upload(
        self,
        filename: str,
        total_size: int,
        peer_name: str,
        peer_kind: str,
        client_id: str,
        transfer_id: str,
        save_dir: Path,
        expected_sha256: Optional[str] = None,
        relative_path: Optional[str] = None,
    ) -> ResumableUpload:
        if total_size < 0:
            raise ValueError("Invalid total_size")
        try:
            free_bytes = shutil.disk_usage(save_dir).free
            if total_size > 0 and (total_size + DISK_SAFETY_MARGIN_BYTES) > free_bytes:
                raise InsufficientStorageError(
                    f"Not enough free disk space ({free_bytes // (1024 * 1024)} MB free)"
                )
        except InsufficientStorageError:
            raise
        except OSError:
            pass

        upload_id = uuid.uuid4().hex[:16]
        up = ResumableUpload(
            upload_id=upload_id,
            filename=sanitize_filename(filename),
            total_size=total_size,
            offset=0,
            peer_name=peer_name[:48],
            peer_kind=peer_kind[:16],
            client_id=client_id,
            transfer_id=transfer_id,
            expected_sha256=(expected_sha256 or "").strip().lower() or None,
            relative_path=relative_path,
        )
        up.part_path(self.parts_dir).write_bytes(b"")
        self._save_meta(up)
        self._uploads[upload_id] = up
        return up

    def get(self, upload_id: str, client_id: Optional[str] = None) -> Optional[ResumableUpload]:
        up = self._uploads.get(upload_id)
        if not up:
            return None
        if client_id is not None and up.client_id != client_id:
            return None
        return up

    async def append_chunk(
        self, upload_id: str, expected_offset: int, chunk_stream, client_id: Optional[str] = None
    ) -> ResumableUpload:
        up = self.get(upload_id, client_id=client_id)
        if not up:
            raise KeyError("Upload session not found")
        if expected_offset != up.offset:
            raise ValueError(f"Offset mismatch: expected {up.offset}, got {expected_offset}")

        part = up.part_path(self.parts_dir)
        bytes_added = 0
        async with aiofiles.open(part, "ab") as f:
            async for chunk in chunk_stream:
                if not chunk:
                    continue
                await f.write(chunk)
                bytes_added += len(chunk)

        up.offset += bytes_added
        self._save_meta(up)
        return up

    async def finalize(
        self,
        upload_id: str,
        save_dir: Path,
        expected_sha256: Optional[str] = None,
        client_id: Optional[str] = None,
    ) -> tuple[ResumableUpload, Path, str, bool]:
        up = self.get(upload_id, client_id=client_id)
        if not up:
            raise KeyError("Upload session not found")

        part = up.part_path(self.parts_dir)
        if not part.exists():
            raise FileNotFoundError("Upload part file missing")

        actual_size = part.stat().st_size
        if up.total_size > 0 and actual_size != up.total_size:
            raise ValueError(f"Incomplete upload: {actual_size}/{up.total_size} bytes received")

        # Stream SHA-256 verification
        hasher = hashlib.sha256()
        async with aiofiles.open(part, "rb") as f:
            while True:
                buf = await f.read(512 * 1024)
                if not buf:
                    break
                hasher.update(buf)
        digest = hasher.hexdigest()

        target_sha = (expected_sha256 or up.expected_sha256 or "").strip().lower()
        verified = False
        if target_sha:
            if not secrets.compare_digest(digest, target_sha):
                self.abort(upload_id)
                raise ValueError("SHA-256 integrity mismatch — resumable upload rejected")
            verified = True

        # Preserve sanitized relative folder if supplied
        dest_dir = save_dir
        if up.relative_path:
            sub = _safe_relative_parent(up.relative_path)
            if sub:
                dest_dir = save_dir / sub
        final_path = unique_destination(dest_dir, up.filename)
        shutil.move(str(part), str(final_path))
        up.meta_path(self.parts_dir).unlink(missing_ok=True)
        self._uploads.pop(upload_id, None)
        return up, final_path, digest, verified

    def abort(self, upload_id: str) -> None:
        up = self._uploads.pop(upload_id, None)
        if up:
            up.part_path(self.parts_dir).unlink(missing_ok=True)
            up.meta_path(self.parts_dir).unlink(missing_ok=True)


def _safe_relative_parent(rel_path: str) -> Optional[Path]:
    """Return safe relative parent subdirectory or None (blocks traversal & absolute paths)."""
    cleaned = rel_path.replace("\\", "/").strip("/")
    parts = [p for p in cleaned.split("/") if p]
    if len(parts) <= 1:
        return None
    safe_dirs = []
    for seg in parts[:-1]:
        if seg in (".", "..") or ":" in seg:
            raise ValueError(f"Unsafe relative path segment: {seg}")
        safe_dirs.append(sanitize_filename(seg))
    return Path(*safe_dirs) if safe_dirs else None
