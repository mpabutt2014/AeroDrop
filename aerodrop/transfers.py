"""Hardened transfer manager: streaming uploads/downloads, honest E2E SHA-256 verification, offer TTL, and disk-space guards."""

from __future__ import annotations

import asyncio
import hashlib
import mimetypes
import os
import re
import secrets
import shutil
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable, Dict, List, Optional
from urllib.parse import quote

import aiofiles
import httpx

from .config import AppConfig

RESERVED_WINDOWS_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}

CHUNK_SIZE = 512 * 1024  # 512 KB streaming chunks for fast LAN throughput
OFFER_TTL_SECONDS = 600.0  # 10-minute max lifetime for accepted upload tokens
DISK_SAFETY_MARGIN_BYTES = 50 * 1024 * 1024  # Keep at least 50 MB free


IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}


def sanitize_relative_parent(rel_path: Optional[str]) -> Optional[Path]:
    """Return safe relative parent subdirectory or None (blocks traversal & drive letters)."""
    if not rel_path:
        return None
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


def pack_folder_to_zip(folder: Path, dest_dir: Path) -> Path:
    """Pack a folder recursively into an uncompressed zip inside dest_dir for fast phone download."""
    import zipfile

    safe_folder = sanitize_filename(folder.name)
    out_zip = dest_dir / f"{uuid.uuid4().hex[:8]}_{safe_folder}.zip"
    with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_STORED) as zf:
        for item in sorted(folder.rglob("*")):
            if item.is_file():
                rel = item.relative_to(folder.parent).as_posix()
                zf.write(item, arcname=rel)
    return out_zip


class InsufficientStorageError(OSError):
    """Raised when destination drive lacks enough free space for an incoming transfer."""


def sanitize_filename(name: str) -> str:
    """Make any incoming filename safe for Windows filesystems."""
    base = Path(name.replace("\\", "/")).name.strip()
    base = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", base)
    base = base.rstrip(" .")
    if not base:
        base = f"file_{int(time.time())}"
    stem = Path(base).stem.upper()
    if stem in RESERVED_WINDOWS_NAMES:
        base = f"_{base}"
    return base[:200]


def unique_destination(directory: Path, filename: str) -> Path:
    """Return a non-colliding file path inside directory."""
    directory.mkdir(parents=True, exist_ok=True)
    safe = sanitize_filename(filename)
    candidate = directory / safe
    if not candidate.exists():
        return candidate
    stem = candidate.stem
    suffix = candidate.suffix
    counter = 1
    while True:
        candidate = directory / f"{stem} ({counter}){suffix}"
        if not candidate.exists():
            return candidate
        counter += 1


def parse_user_agent(ua: str) -> tuple[str, str]:
    """Return (friendly_name, device_kind) from a browser User-Agent string."""
    u = (ua or "").lower()
    if "iphone" in u:
        return ("iPhone", "iphone")
    if "ipad" in u:
        return ("iPad", "ipad")
    if "android" in u:
        m = re.search(r"android [^;]+;\s*([^)]+)\)", ua or "", re.IGNORECASE)
        if m:
            model = m.group(1).split("Build")[0].strip()
            if model and len(model) <= 28:
                return (model, "android")
        return ("Android Phone", "android")
    if "macintosh" in u or "mac os x" in u:
        return ("Mac Browser", "mac")
    if "windows" in u:
        return ("Windows Browser", "browser")
    return ("Mobile Device", "phone")


async def compute_file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    async with aiofiles.open(path, "rb") as f:
        while True:
            chunk = await f.read(CHUNK_SIZE)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


@dataclass
class MobileClient:
    client_id: str
    name: str
    kind: str
    ip: str
    connected_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        return {
            "id": self.client_id,
            "name": self.name,
            "kind": self.kind,
            "ip": self.ip,
            "connected_at": self.connected_at,
        }


@dataclass
class SharedFile:
    file_id: str
    name: str
    size: int
    mime: str
    path: Path
    sha256: Optional[str] = None
    is_temp: bool = False
    target_client_id: Optional[str] = None
    created_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        return {
            "id": self.file_id,
            "name": self.name,
            "size": self.size,
            "mime": self.mime,
            "is_image": self.mime.startswith("image/"),
            "sha256": self.sha256,
            "target_client_id": self.target_client_id,
            "created_at": self.created_at,
        }


@dataclass
class TransferRecord:
    transfer_id: str
    direction: str  # "in" | "out"
    peer_name: str
    peer_kind: str
    filename: str
    size: int
    transferred: int = 0
    speed_bps: float = 0.0
    status: str = "active"  # pending | active | done | error | declined
    saved_path: Optional[str] = None
    sha256: Optional[str] = None
    sha256_verified: bool = False  # True ONLY when sender-supplied SHA-256 matched!
    error: Optional[str] = None
    timestamp: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        pct = 100.0 if self.status == "done" else (
            min(99.9, (self.transferred / self.size) * 100.0) if self.size > 0 else 0.0
        )
        has_thumb = bool(
            self.status == "done"
            and self.saved_path
            and Path(self.saved_path).suffix.lower() in IMAGE_EXTS
            and Path(self.saved_path).exists()
        )
        return {
            "id": self.transfer_id,
            "direction": self.direction,
            "peer_name": self.peer_name,
            "peer_kind": self.peer_kind,
            "filename": self.filename,
            "size": self.size,
            "transferred": self.transferred,
            "percent": round(pct, 1),
            "speed_bps": round(self.speed_bps, 1),
            "status": self.status,
            "saved_path": self.saved_path,
            "has_thumb": has_thumb,
            "sha256": self.sha256,
            "sha256_short": self.sha256[:12] if self.sha256 else None,
            "sha256_verified": self.sha256_verified,
            "error": self.error,
            "timestamp": self.timestamp,
        }


@dataclass
class IncomingOffer:
    offer_id: str
    sender_name: str
    sender_kind: str
    sender_ip: str
    files: List[dict]
    total_size: int
    sender_device_id: str = ""
    decision_event: asyncio.Event = field(default_factory=asyncio.Event)
    decision: Optional[str] = None
    upload_token: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    created_at: float = field(default_factory=time.time)
    accepted_at: float = 0.0
    files_received: int = 0

    def is_expired(self, now: Optional[float] = None) -> bool:
        t = now if now is not None else time.time()
        ref = self.accepted_at or self.created_at
        return (t - ref) > OFFER_TTL_SECONDS

    def to_dict(self) -> dict:
        return {
            "id": self.offer_id,
            "sender_name": self.sender_name,
            "sender_kind": self.sender_kind,
            "sender_ip": self.sender_ip,
            "sender_device_id": self.sender_device_id,
            "files": self.files,
            "total_size": self.total_size,
            "created_at": self.created_at,
        }


@dataclass
class TextDrop:
    drop_id: str
    text: str
    sender_name: str
    sender_kind: str
    direction: str  # "in" | "out"
    timestamp: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        return {
            "id": self.drop_id,
            "text": self.text,
            "sender_name": self.sender_name,
            "sender_kind": self.sender_kind,
            "direction": self.direction,
            "timestamp": self.timestamp,
        }


class TransferManager:
    """Coordinates streaming transfers, E2E SHA-256 verification, bounded offer TTLs, and disk safety."""

    def __init__(
        self,
        config: AppConfig,
        notify_desktop: Callable[[dict], Awaitable[None]],
        notify_mobile: Callable[[dict, Optional[str]], Awaitable[None]],
    ) -> None:
        self.config = config
        self._notify_desktop = notify_desktop
        self._notify_mobile = notify_mobile

        self.staging_dir = Path(tempfile.mkdtemp(prefix="aerodrop_stage_"))
        self.mobile_clients: Dict[str, MobileClient] = {}
        self.shared_files: Dict[str, SharedFile] = {}
        self.transfers: Dict[str, TransferRecord] = {}
        self.pending_offers: Dict[str, IncomingOffer] = {}
        self.accepted_offers: Dict[str, IncomingOffer] = {}
        self.text_drops: List[TextDrop] = []

    def cleanup(self) -> None:
        shutil.rmtree(self.staging_dir, ignore_errors=True)

    # --- Mobile Client Management ---

    async def register_mobile(self, client: MobileClient) -> None:
        self.mobile_clients[client.client_id] = client
        await self._notify_desktop({"type": "devices_updated"})

    async def unregister_mobile(self, client_id: str) -> None:
        if client_id in self.mobile_clients:
            del self.mobile_clients[client_id]
            await self._notify_desktop({"type": "devices_updated"})

    async def rename_mobile(self, client_id: str, new_name: str) -> None:
        client = self.mobile_clients.get(client_id)
        if client:
            clean = new_name.strip()[:40]
            if clean:
                client.name = clean
                await self._notify_desktop({"type": "devices_updated"})

    def list_mobile_clients(self) -> List[dict]:
        return [c.to_dict() for c in self.mobile_clients.values()]

    # --- Shared Files (PC -> Phone) ---

    async def add_shared_file(
        self,
        path: Path,
        original_name: Optional[str] = None,
        is_temp: bool = False,
        target_client_id: Optional[str] = None,
        sha256: Optional[str] = None,
    ) -> SharedFile:
        name = sanitize_filename(original_name or path.name)
        size = path.stat().st_size
        mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
        sf = SharedFile(
            file_id=uuid.uuid4().hex[:12],
            name=name,
            size=size,
            mime=mime,
            path=path,
            sha256=sha256,
            is_temp=is_temp,
            target_client_id=target_client_id,
        )
        self.shared_files[sf.file_id] = sf
        await self._broadcast_shared_files(target_client_id)
        return sf

    async def remove_shared_file(self, file_id: str) -> bool:
        sf = self.shared_files.pop(file_id, None)
        if not sf:
            return False
        if sf.is_temp:
            try:
                sf.path.unlink(missing_ok=True)
            except OSError:
                pass
        await self._broadcast_shared_files(None)
        return True

    async def clear_shared_files(self) -> None:
        for sf in list(self.shared_files.values()):
            if sf.is_temp:
                try:
                    sf.path.unlink(missing_ok=True)
                except OSError:
                    pass
        self.shared_files.clear()
        await self._broadcast_shared_files(None)

    def list_shared_files(self, client_id: Optional[str] = None) -> List[dict]:
        items = sorted(
            self.shared_files.values(), key=lambda x: x.created_at, reverse=True
        )
        result = []
        for sf in items:
            if not sf.path.exists():
                continue
            if client_id is None or sf.target_client_id in (None, client_id):
                result.append(sf.to_dict())
        return result

    async def _broadcast_shared_files(self, target_client_id: Optional[str]) -> None:
        await self._notify_desktop(
            {"type": "shared_files", "files": self.list_shared_files()}
        )
        await self._notify_mobile(
            {"type": "shared_files_changed"}, target_client_id
        )

    # --- Transfer Records ---

    def list_transfers(self) -> List[dict]:
        return [
            t.to_dict()
            for t in sorted(
                self.transfers.values(), key=lambda x: x.timestamp, reverse=True
            )[:60]
        ]

    async def create_transfer(
        self,
        direction: str,
        peer_name: str,
        peer_kind: str,
        filename: str,
        size: int,
        status: str = "active",
    ) -> TransferRecord:
        rec = TransferRecord(
            transfer_id=uuid.uuid4().hex[:12],
            direction=direction,
            peer_name=peer_name,
            peer_kind=peer_kind,
            filename=filename,
            size=size,
            status=status,
        )
        self.transfers[rec.transfer_id] = rec
        # Keep in-memory history bounded
        if len(self.transfers) > 120:
            oldest = sorted(self.transfers.values(), key=lambda x: x.timestamp)[:-80]
            for item in oldest:
                self.transfers.pop(item.transfer_id, None)
        await self._notify_desktop({"type": "transfer_update", "transfer": rec.to_dict()})
        return rec

    async def update_transfer(self, rec: TransferRecord) -> None:
        await self._notify_desktop({"type": "transfer_update", "transfer": rec.to_dict()})

    # --- Incoming Offers (with TTL & Auto-Cleanup) ---

    def prune_expired_offers(self) -> None:
        now = time.time()
        expired = [oid for oid, o in self.accepted_offers.items() if o.is_expired(now)]
        for oid in expired:
            self.accepted_offers.pop(oid, None)

    async def create_offer(
        self,
        sender_name: str,
        sender_kind: str,
        sender_ip: str,
        files: List[dict],
        auto_accept: bool = False,
        sender_device_id: str = "",
    ) -> IncomingOffer:
        self.prune_expired_offers()
        total_size = sum(max(0, int(f.get("size", 0) or 0)) for f in files)
        offer = IncomingOffer(
            offer_id=uuid.uuid4().hex[:12],
            sender_name=sender_name,
            sender_kind=sender_kind,
            sender_ip=sender_ip,
            files=files,
            total_size=total_size,
            sender_device_id=sender_device_id,
        )
        if auto_accept:
            offer.decision = "accepted"
            offer.accepted_at = time.time()
            offer.decision_event.set()
            self.accepted_offers[offer.offer_id] = offer
            return offer

        self.pending_offers[offer.offer_id] = offer
        await self._notify_desktop({"type": "incoming_offer", "offer": offer.to_dict()})
        return offer

    async def resolve_offer(self, offer_id: str, accept: bool) -> bool:
        offer = self.pending_offers.pop(offer_id, None)
        if not offer:
            return False
        offer.decision = "accepted" if accept else "declined"
        if accept:
            offer.accepted_at = time.time()
            self.accepted_offers[offer.offer_id] = offer
        offer.decision_event.set()
        await self._notify_desktop(
            {"type": "offer_resolved", "offer_id": offer_id, "accepted": accept}
        )
        return True

    def validate_offer_token(self, offer_id: str, token: str) -> Optional[IncomingOffer]:
        self.prune_expired_offers()
        offer = self.accepted_offers.get(offer_id)
        if offer and secrets.compare_digest(offer.upload_token, token or ""):
            return offer
        return None

    def mark_offer_file_completed(self, offer: IncomingOffer) -> None:
        offer.files_received += 1
        if offer.files_received >= max(1, len(offer.files)):
            self.accepted_offers.pop(offer.offer_id, None)

    # --- Clipboard / Text Drops ---

    async def add_text_drop(
        self,
        text: str,
        sender_name: str,
        sender_kind: str,
        direction: str,
        notify_phones: bool = True,
    ) -> TextDrop:
        drop = TextDrop(
            drop_id=uuid.uuid4().hex[:10],
            text=text[:10000],
            sender_name=sender_name,
            sender_kind=sender_kind,
            direction=direction,
        )
        self.text_drops.insert(0, drop)
        self.text_drops = self.text_drops[:30]
        await self._notify_desktop({"type": "text_drop", "drop": drop.to_dict()})
        if notify_phones:
            await self._notify_mobile({"type": "text_drop", "drop": drop.to_dict()}, None)
        return drop

    def list_text_drops(self) -> List[dict]:
        return [d.to_dict() for d in self.text_drops]

    # --- Stream Incoming File to Disk with Disk Guard & Honest E2E SHA-256 ---

    async def save_stream_to_disk(
        self,
        stream_iter,
        filename: str,
        expected_size: int,
        peer_name: str,
        peer_kind: str,
        expected_sha256: Optional[str] = None,
        relative_path: Optional[str] = None,
    ) -> TransferRecord:
        save_dir = self.config.ensure_save_dir()

        # Pre-flight free disk space check
        try:
            free_bytes = shutil.disk_usage(save_dir).free
            if expected_size > 0 and (expected_size + DISK_SAFETY_MARGIN_BYTES) > free_bytes:
                raise InsufficientStorageError(
                    f"Not enough free disk space in {save_dir} ({free_bytes // (1024*1024)} MB free)"
                )
        except InsufficientStorageError:
            raise
        except OSError:
            pass

        dest_dir = save_dir
        sub_parent = sanitize_relative_parent(relative_path)
        if sub_parent:
            dest_dir = save_dir / sub_parent
        final_path = unique_destination(dest_dir, filename)
        part_path = final_path.with_name(f".{final_path.name}.{uuid.uuid4().hex[:6]}.part")

        rec = await self.create_transfer(
            direction="in",
            peer_name=peer_name,
            peer_kind=peer_kind,
            filename=final_path.name,
            size=expected_size,
            status="active",
        )

        hasher = hashlib.sha256()
        start_time = time.monotonic()
        last_broadcast = start_time
        bytes_written = 0

        try:
            async with aiofiles.open(part_path, "wb") as f:
                async for chunk in stream_iter:
                    if not chunk:
                        continue
                    await f.write(chunk)
                    hasher.update(chunk)
                    bytes_written += len(chunk)
                    now = time.monotonic()
                    if now - last_broadcast >= 0.12:
                        elapsed = max(0.001, now - start_time)
                        rec.transferred = bytes_written
                        if rec.size < bytes_written:
                            rec.size = bytes_written
                        rec.speed_bps = bytes_written / elapsed
                        await self.update_transfer(rec)
                        last_broadcast = now

            digest = hasher.hexdigest()
            expected_clean = (expected_sha256 or "").strip().lower()
            if expected_clean:
                if not secrets.compare_digest(digest, expected_clean):
                    part_path.unlink(missing_ok=True)
                    rec.status = "error"
                    rec.error = "SHA-256 integrity mismatch — file rejected"
                    await self.update_transfer(rec)
                    raise ValueError(rec.error)
                rec.sha256_verified = True
            else:
                # Recorded locally, but not end-to-end verified against a sender digest
                rec.sha256_verified = False

            os.replace(part_path, final_path)
            elapsed = max(0.001, time.monotonic() - start_time)
            rec.size = bytes_written
            rec.transferred = bytes_written
            rec.speed_bps = bytes_written / elapsed
            rec.sha256 = digest
            rec.status = "done"
            rec.saved_path = str(final_path)
            await self.update_transfer(rec)
            return rec

        except Exception as exc:
            part_path.unlink(missing_ok=True)
            rec.status = "error"
            rec.error = str(exc)
            await self.update_transfer(rec)
            raise

    # --- PC-to-PC Outgoing Transfer (with End-to-End SHA-256 Verification) ---

    async def send_files_to_peer(
        self,
        peer_ip: str,
        peer_port: int,
        peer_name: str,
        files: List[tuple[Path, str, bool]],
    ) -> dict:
        """Offer files to a remote AeroDrop PC and stream them with SHA-256 integrity headers."""
        base_url = f"http://{peer_ip}:{peer_port}"
        file_meta = [
            {"name": display_name, "size": path.stat().st_size}
            for path, display_name, _ in files
        ]

        records: List[TransferRecord] = []
        for path, display_name, _ in files:
            rec = await self.create_transfer(
                direction="out",
                peer_name=peer_name,
                peer_kind="pc",
                filename=display_name,
                size=path.stat().st_size,
                status="pending",
            )
            records.append(rec)

        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(65.0, connect=6.0)) as client:
                offer_resp = await client.post(
                    f"{base_url}/api/peer/offer",
                    json={
                        "sender_id": self.config.device_id,
                        "sender_name": self.config.device_name,
                        "files": file_meta,
                    },
                )
                offer_resp.raise_for_status()
                offer_data = offer_resp.json()

                if not offer_data.get("accepted"):
                    reason = offer_data.get("reason", "Declined by recipient")
                    for rec in records:
                        rec.status = "declined"
                        rec.error = reason
                        await self.update_transfer(rec)
                    return {"accepted": False, "reason": reason}

                offer_id = offer_data["offer_id"]
                token = offer_data["upload_token"]

                for idx, ((path, display_name, _), rec) in enumerate(zip(files, records)):
                    rec.status = "active"
                    await self.update_transfer(rec)
                    file_sha = await compute_file_sha256(path)
                    start_time = time.monotonic()

                    async def file_chunk_generator(file_path: Path, record: TransferRecord):
                        sent = 0
                        last_push = time.monotonic()
                        async with aiofiles.open(file_path, "rb") as f:
                            while True:
                                chunk = await f.read(CHUNK_SIZE)
                                if not chunk:
                                    break
                                sent += len(chunk)
                                now = time.monotonic()
                                if now - last_push >= 0.12:
                                    elapsed = max(0.001, now - start_time)
                                    record.transferred = sent
                                    record.speed_bps = sent / elapsed
                                    await self.update_transfer(record)
                                    last_push = now
                                yield chunk

                    put_headers = {
                        "X-Transfer-Token": token,
                        "X-Filename": quote(Path(display_name).name, safe=""),
                        "X-File-Size": str(path.stat().st_size),
                        "X-Content-SHA256": file_sha,
                    }
                    if "/" in display_name or "\\" in display_name:
                        put_headers["X-Relative-Path"] = quote(display_name, safe="")
                    put_resp = await client.put(
                        f"{base_url}/api/peer/upload/{offer_id}/{idx}",
                        headers=put_headers,
                        content=file_chunk_generator(path, rec),
                        timeout=httpx.Timeout(None, connect=10.0),
                    )
                    put_resp.raise_for_status()

                    elapsed = max(0.001, time.monotonic() - start_time)
                    rec.transferred = rec.size
                    rec.speed_bps = rec.size / elapsed if rec.size > 0 else 0
                    rec.sha256 = file_sha
                    rec.sha256_verified = True
                    rec.status = "done"
                    await self.update_transfer(rec)

                return {"accepted": True, "count": len(files)}

        except Exception as exc:
            for rec in records:
                if rec.status in ("pending", "active"):
                    rec.status = "error"
                    rec.error = str(exc)
                    await self.update_transfer(rec)
            return {"accepted": False, "reason": str(exc)}
        finally:
            for path, _, cleanup_after in files:
                if cleanup_after:
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        pass
