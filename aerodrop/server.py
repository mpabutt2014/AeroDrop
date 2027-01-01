"""AeroDrop v3.0 FastAPI Server: Resumable Chunked Uploads, Folder Sharing, Trusted Devices, Clipboard Beam, Auto-Updater & Direct Mode."""

from __future__ import annotations

import asyncio
import hashlib
import io
import os
import re
import secrets
import subprocess
import tempfile
import time
import uuid
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Dict, List, Optional, Set
from urllib.parse import quote, unquote

import aiofiles
import httpx
from fastapi import (
    FastAPI,
    HTTPException,
    Query,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    RedirectResponse,
)
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask

from . import __app_name__, __version__
from .captive import CaptiveDnsServer
from .clipboard import ClipboardItem, ClipboardWatcher
from .config import AppConfig, generate_pin, list_network_interfaces, resource_path
from .direct import DirectModeManager
from .discovery import PeerDiscovery
from .qr import make_qr_svg
from .resumable import DEFAULT_CHUNK_SIZE, ResumableUploadManager
from .security import (
    DeviceSession,
    PeerGuard,
    PinRateLimiter,
    SESSION_COOKIE_NAME,
    SESSION_TTL_SECONDS,
    SessionManager,
    configure_windows_firewall,
)
from .transfers import (
    IMAGE_EXTS,
    InsufficientStorageError,
    MobileClient,
    TransferManager,
    pack_folder_to_zip,
    parse_user_agent,
    sanitize_filename,
)
from .trust import TrustedDeviceStore
from .updater import check_for_updates, download_and_launch_update

STATIC_DIR = resource_path("static")


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _is_localhost(request: Request) -> bool:
    return _client_ip(request) in ("127.0.0.1", "::1", "localhost", "testclient")


def _require_localhost(request: Request) -> None:
    if not _is_localhost(request):
        raise HTTPException(status_code=403, detail="Desktop API is local-only")


def _extract_session_token(request: Request, token_query: Optional[str] = None) -> Optional[str]:
    auth = request.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    cookie_tok = request.cookies.get(SESSION_COOKIE_NAME)
    if cookie_tok:
        return cookie_tok.strip()
    return request.headers.get("X-AeroDrop-Token") or token_query


def _content_disposition(disposition: str, filename: str) -> str:
    ascii_fallback = re.sub(r"[^\x20-\x7e]", "_", filename).replace('"', "'").replace("\\", "_")
    ascii_fallback = ascii_fallback.strip() or "download"
    encoded = quote(filename, safe="")
    return f'{disposition}; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded}'


def _parse_non_negative_int(raw: Optional[str], field_name: str) -> int:
    if not raw:
        return 0
    try:
        val = int(raw)
        if val < 0:
            raise ValueError("negative")
        return val
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid {field_name} header")


def _native_pick_files() -> List[str]:
    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        paths = filedialog.askopenfilenames(title="Select files to share via AeroDrop")
        root.destroy()
        return list(paths) if paths else []
    except Exception:
        return []


def _native_pick_folder(title: str, initial_dir: Optional[str] = None) -> Optional[str]:
    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        kwargs = {"title": title}
        if initial_dir:
            kwargs["initialdir"] = initial_dir
        chosen = filedialog.askdirectory(**kwargs)
        root.destroy()
        return chosen or None
    except Exception:
        return None


def _build_temp_zip(file_paths: List[tuple[Path, str]]) -> Path:
    fd, tmp_name = tempfile.mkstemp(prefix="aerodrop_bundle_", suffix=".zip")
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_STORED) as zf:
            used_names: set[str] = set()
            for fpath, name in file_paths:
                arcname = name
                counter = 1
                while arcname in used_names:
                    stem = Path(name).stem
                    suf = Path(name).suffix
                    arcname = f"{stem}_{counter}{suf}"
                    counter += 1
                used_names.add(arcname)
                zf.write(fpath, arcname=arcname)
        return tmp_path
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _make_jpeg_thumbnail(file_path: Path) -> bytes:
    from PIL import Image

    with Image.open(file_path) as im:
        im = im.convert("RGB")
        im.thumbnail((112, 112), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=82)
        return buf.getvalue()


def create_app(
    config: Optional[AppConfig] = None,
    http_port: Optional[int] = None,
    enable_discovery: bool = True,
    enable_clipboard: bool = True,
    trust_store_path: Optional[Path] = None,
    resumable_dir: Optional[Path] = None,
) -> FastAPI:
    cfg = config or AppConfig.load()
    port = http_port or cfg.port

    rate_limiter = PinRateLimiter()
    peer_guard = PeerGuard()
    sessions = SessionManager()
    direct_mgr = DirectModeManager()
    captive_dns = CaptiveDnsServer()
    trust_store = TrustedDeviceStore(trust_store_path)
    resumable_mgr = ResumableUploadManager(resumable_dir)

    desktop_sockets: Set[WebSocket] = set()
    mobile_sockets: Dict[str, WebSocket] = {}

    async def notify_desktop(payload: dict) -> None:
        dead: List[WebSocket] = []
        for ws in list(desktop_sockets):
            try:
                await ws.send_json(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            desktop_sockets.discard(ws)

    async def notify_mobile(payload: dict, target_client_id: Optional[str]) -> None:
        dead: List[str] = []
        targets = (
            [(target_client_id, mobile_sockets[target_client_id])]
            if target_client_id and target_client_id in mobile_sockets
            else list(mobile_sockets.items())
        )
        for cid, ws in targets:
            try:
                await ws.send_json(payload)
            except Exception:
                dead.append(cid)
        for cid in dead:
            mobile_sockets.pop(cid, None)

    transfers = TransferManager(cfg, notify_desktop, notify_mobile)

    async def on_peers_changed() -> None:
        await notify_desktop({"type": "devices_updated"})

    async def on_clipboard_item(item: ClipboardItem) -> None:
        await notify_desktop({"type": "clipboard_item", "item": item.to_dict()})
        if cfg.clipboard_sync_enabled and item.kind == "text" and item.text:
            await transfers.add_text_drop(
                text=item.text,
                sender_name=f"{cfg.device_name} (Clipboard)",
                sender_kind="pc",
                direction="out",
                notify_phones=True,
            )

    discovery = PeerDiscovery(cfg, port, on_peers_changed)
    clipboard_watcher = ClipboardWatcher(on_clipboard_item)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if enable_discovery:
            await discovery.start()
        if enable_clipboard:
            await clipboard_watcher.start()
        try:
            yield
        finally:
            if enable_clipboard:
                await clipboard_watcher.stop()
            await captive_dns.stop()
            await direct_mgr.stop()
            if enable_discovery:
                await discovery.stop()
            transfers.cleanup()

    app = FastAPI(title=__app_name__, version=__version__, lifespan=lifespan)
    app.state.config = cfg
    app.state.transfers = transfers
    app.state.discovery = discovery
    app.state.sessions = sessions
    app.state.rate_limiter = rate_limiter
    app.state.peer_guard = peer_guard
    app.state.direct_mgr = direct_mgr
    app.state.captive_dns = captive_dns
    app.state.trust_store = trust_store
    app.state.resumable_mgr = resumable_mgr
    app.state.clipboard_watcher = clipboard_watcher
    app.state.port = port

    @app.middleware("http")
    async def add_security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    # ------------------------------------------------------------------
    # Pages & Captive Portal Probes
    # ------------------------------------------------------------------

    @app.get("/", response_class=HTMLResponse)
    async def root_page(request: Request):
        if _is_localhost(request):
            return FileResponse(STATIC_DIR / "desktop.html")
        return FileResponse(STATIC_DIR / "mobile.html")

    @app.get("/desktop", response_class=HTMLResponse)
    async def desktop_page(request: Request):
        _require_localhost(request)
        return FileResponse(STATIC_DIR / "desktop.html")

    @app.get("/mobile", response_class=HTMLResponse)
    async def mobile_page():
        return FileResponse(STATIC_DIR / "mobile.html")

    @app.get("/hotspot-detect.html")
    @app.get("/generate_204")
    @app.get("/connecttest.txt")
    @app.get("/ncsi.txt")
    async def captive_portal_probe():
        return RedirectResponse(url="/mobile?direct=1", status_code=302)

    # ------------------------------------------------------------------
    # Desktop State, Direct Mode, Trusted Devices, Clipboard & Updater
    # ------------------------------------------------------------------

    async def _build_pairing_info(force_refresh: bool = False) -> dict:
        adapters = await asyncio.to_thread(list_network_interfaces, force_refresh)
        valid_ips = {a["ip"] for a in adapters}
        if cfg.preferred_ip and cfg.preferred_ip in valid_ips:
            ip = cfg.preferred_ip
        else:
            ip = adapters[0]["ip"] if adapters else "127.0.0.1"
        mobile_url = f"http://{ip}:{port}/mobile?pin={cfg.pin}"
        manual_url = f"http://{ip}:{port}/mobile"
        return {
            "ip": ip,
            "port": port,
            "pin": cfg.pin,
            "mobile_url": mobile_url,
            "manual_url": manual_url,
            "qr_svg": make_qr_svg(mobile_url),
            "adapters": adapters,
        }

    @app.get("/api/state")
    async def get_state(request: Request, refresh: bool = Query(default=False)):
        _require_localhost(request)
        pairing = await _build_pairing_info(force_refresh=refresh)
        return {
            "app": __app_name__,
            "version": __version__,
            "device": {
                "id": cfg.device_id,
                "name": cfg.device_name,
                "save_dir": cfg.save_dir,
                "auto_accept_phones": cfg.auto_accept_phones,
                "auto_accept_peers": cfg.auto_accept_peers,
                "receiving_mode": cfg.receiving_mode,
                "sound_enabled": cfg.sound_enabled,
                "tray_enabled": cfg.tray_enabled,
                "clipboard_sync_enabled": cfg.clipboard_sync_enabled,
                "theme": cfg.theme,
                "preferred_ip": cfg.preferred_ip,
            },
            "security": {
                "mode": "HttpOnly Cookie + Trusted Keys + E2E SHA-256",
                "active_sessions": sessions.active_count(),
                "pin_lockout_max": rate_limiter.max_failures,
                "blocked_ips": sorted(peer_guard.blocked_ips),
                "trusted_devices": trust_store.list_public(),
            },
            "pairing": pairing,
            "direct": direct_mgr.state.to_dict(port, cfg.pin),
            "clipboard_latest": (
                clipboard_watcher.latest.to_dict() if clipboard_watcher.latest else None
            ),
            "peers": discovery.list_peers(),
            "phones": transfers.list_mobile_clients(),
            "shared_files": transfers.list_shared_files(),
            "transfers": transfers.list_transfers(),
            "pending_offers": [o.to_dict() for o in transfers.pending_offers.values()],
            "text_drops": transfers.list_text_drops(),
        }

    @app.post("/api/direct/start")
    async def start_direct_mode(request: Request):
        _require_localhost(request)
        st = await direct_mgr.start()
        if st.active:
            st.captive_dns_active = await captive_dns.start(st.ip)
            await asyncio.to_thread(list_network_interfaces, True)
        await notify_desktop({"type": "state_refresh"})
        return {"ok": st.active, "direct": st.to_dict(port, cfg.pin)}

    @app.post("/api/direct/stop")
    async def stop_direct_mode(request: Request):
        _require_localhost(request)
        await captive_dns.stop()
        st = await direct_mgr.stop()
        await asyncio.to_thread(list_network_interfaces, True)
        await notify_desktop({"type": "state_refresh"})
        return {"ok": True, "direct": st.to_dict(port, cfg.pin)}

    @app.post("/api/settings")
    async def update_settings(request: Request):
        _require_localhost(request)
        body = await request.json()
        if "device_name" in body and str(body["device_name"]).strip():
            cfg.device_name = str(body["device_name"]).strip()[:48]
        if "save_dir" in body and str(body["save_dir"]).strip():
            new_dir = Path(str(body["save_dir"]).strip())
            new_dir.mkdir(parents=True, exist_ok=True)
            cfg.save_dir = str(new_dir)
        if "auto_accept_phones" in body:
            cfg.auto_accept_phones = bool(body["auto_accept_phones"])
        if "auto_accept_peers" in body:
            cfg.auto_accept_peers = bool(body["auto_accept_peers"])
        if "receiving_mode" in body and body["receiving_mode"] in ("everyone", "paired_only", "off"):
            cfg.receiving_mode = body["receiving_mode"]
        if "sound_enabled" in body:
            cfg.sound_enabled = bool(body["sound_enabled"])
        if "tray_enabled" in body:
            cfg.tray_enabled = bool(body["tray_enabled"])
        if "clipboard_sync_enabled" in body:
            cfg.clipboard_sync_enabled = bool(body["clipboard_sync_enabled"])
        if "theme" in body and body["theme"] in ("dark", "light"):
            cfg.theme = body["theme"]
        if "preferred_ip" in body:
            cfg.preferred_ip = str(body["preferred_ip"]).strip()
        cfg.save()
        await notify_desktop({"type": "state_refresh"})
        return {"ok": True, "pairing": await _build_pairing_info()}

    @app.post("/api/pin/regenerate")
    async def regenerate_pin(request: Request):
        _require_localhost(request)
        cfg.pin = generate_pin()
        sessions.revoke_all()
        for cid, ws in list(mobile_sockets.items()):
            try:
                await ws.close(code=4001, reason="PIN regenerated")
            except Exception:
                pass
            mobile_sockets.pop(cid, None)
            await transfers.unregister_mobile(cid)
        await notify_desktop({"type": "state_refresh"})
        return {"ok": True, "pairing": await _build_pairing_info()}

    @app.post("/api/phones/{client_id}/revoke")
    async def revoke_phone(client_id: str, request: Request):
        _require_localhost(request)
        sessions.revoke_client(client_id)
        ws = mobile_sockets.pop(client_id, None)
        if ws:
            try:
                await ws.close(code=4002, reason="Revoked by host PC")
            except Exception:
                pass
        await transfers.unregister_mobile(client_id)
        await notify_desktop({"type": "state_refresh"})
        return {"ok": True}

    @app.delete("/api/trusted/{device_id}")
    async def revoke_trusted_device(device_id: str, request: Request):
        _require_localhost(request)
        removed = trust_store.revoke(device_id)
        await notify_desktop({"type": "state_refresh"})
        return {"ok": removed, "trusted_devices": trust_store.list_public()}

    @app.post("/api/peers/block")
    async def block_peer_ip(request: Request):
        _require_localhost(request)
        body = await request.json()
        ip = str(body.get("ip", "")).strip()
        if ip:
            peer_guard.block_ip(ip)
            for oid, offer in list(transfers.pending_offers.items()):
                if offer.sender_ip == ip:
                    await transfers.resolve_offer(oid, False)
        await notify_desktop({"type": "state_refresh"})
        return {"ok": True, "blocked_ips": sorted(peer_guard.blocked_ips)}

    @app.post("/api/peers/unblock")
    async def unblock_peer_ip(request: Request):
        _require_localhost(request)
        body = await request.json()
        ip = str(body.get("ip", "")).strip()
        if ip:
            peer_guard.unblock_ip(ip)
        await notify_desktop({"type": "state_refresh"})
        return {"ok": True, "blocked_ips": sorted(peer_guard.blocked_ips)}

    @app.post("/api/firewall/setup")
    async def setup_firewall(request: Request):
        _require_localhost(request)
        ok, message = await asyncio.to_thread(configure_windows_firewall)
        return {"ok": ok, "message": message}

    # --- Verified Auto-Updater ---

    @app.get("/api/updates/check")
    async def api_check_updates(request: Request):
        _require_localhost(request)
        return await check_for_updates(__version__)

    @app.post("/api/updates/install")
    async def api_install_update(request: Request):
        _require_localhost(request)
        body = await request.json()
        return await download_and_launch_update(
            str(body.get("exe_url", "")), str(body.get("sums_url", ""))
        )

    # --- Universal Clipboard & Screenshot Beam ---

    @app.post("/api/clipboard/beam")
    async def beam_clipboard(request: Request):
        _require_localhost(request)
        item = clipboard_watcher.latest
        if not item:
            raise HTTPException(status_code=404, detail="No clipboard item captured yet")
        if item.kind == "image" and item.path and Path(item.path).exists():
            sf = await transfers.add_shared_file(
                Path(item.path), original_name=item.name or "Screenshot.png", is_temp=False
            )
            return {"ok": True, "kind": "image", "file": sf.to_dict()}
        if item.kind == "text" and item.text:
            drop = await transfers.add_text_drop(
                text=item.text,
                sender_name=cfg.device_name,
                sender_kind="pc",
                direction="out",
                notify_phones=True,
            )
            return {"ok": True, "kind": "text", "drop": drop.to_dict()}
        raise HTTPException(status_code=400, detail="Clipboard item no longer available")

    @app.get("/api/clipboard/preview")
    async def clipboard_preview(request: Request):
        _require_localhost(request)
        item = clipboard_watcher.latest
        if not item or item.kind != "image" or not item.path or not Path(item.path).exists():
            raise HTTPException(status_code=404, detail="No screenshot in clipboard")
        return FileResponse(path=item.path, media_type="image/png")

    # --- Inline Image Thumbnails for Received Transfers ---

    @app.get("/api/transfers/{transfer_id}/thumb")
    async def transfer_thumbnail(transfer_id: str, request: Request):
        _require_localhost(request)
        rec = transfers.transfers.get(transfer_id)
        if not rec or not rec.saved_path:
            raise HTTPException(status_code=404, detail="Transfer not found")
        fp = Path(rec.saved_path)
        if not fp.exists() or fp.suffix.lower() not in IMAGE_EXTS:
            raise HTTPException(status_code=404, detail="Thumbnail unavailable")
        try:
            jpg = await asyncio.to_thread(_make_jpeg_thumbnail, fp)
            return Response(content=jpg, media_type="image/jpeg")
        except Exception:
            raise HTTPException(status_code=404, detail="Could not generate thumbnail")

    # --- Native Pickers (Files, Save Folder, Recursive Folder Share) ---

    @app.post("/api/dialog/pick-folder")
    async def pick_folder(request: Request):
        _require_localhost(request)
        chosen = await asyncio.to_thread(_native_pick_folder, "Choose AeroDrop Save Folder", cfg.save_dir)
        if chosen:
            cfg.save_dir = chosen
            cfg.ensure_save_dir()
            cfg.save()
            await notify_desktop({"type": "state_refresh"})
        return {"path": chosen}

    @app.post("/api/dialog/pick-folder-share")
    async def pick_folder_and_share(request: Request):
        """Recursively share an entire folder to a nearby PC (tree-preserving) or to Phones (ZIP)."""
        _require_localhost(request)
        body = (
            await request.json()
            if request.headers.get("content-type", "").startswith("application/json")
            else {}
        )
        target_type = body.get("target_type", "phone")
        target_id = body.get("target_id")

        chosen = await asyncio.to_thread(_native_pick_folder, "Select folder to share via AeroDrop")
        if not chosen:
            return {"selected": 0}
        folder = Path(chosen)
        if not folder.is_dir():
            return {"selected": 0}

        if target_type == "pc" and target_id:
            peer = discovery.get_peer(target_id)
            if not peer:
                raise HTTPException(status_code=404, detail="Peer PC is no longer online")
            file_tuples = [
                (p, p.relative_to(folder.parent).as_posix(), False)
                for p in sorted(folder.rglob("*"))
                if p.is_file()
            ]
            if not file_tuples:
                return {"selected": 0}
            asyncio.create_task(
                transfers.send_files_to_peer(peer.ip, peer.port, peer.name, file_tuples)
            )
            return {"selected": len(file_tuples), "mode": "pc", "folder": folder.name}

        zip_path = await asyncio.to_thread(pack_folder_to_zip, folder, transfers.staging_dir)
        sf = await transfers.add_shared_file(
            zip_path,
            original_name=f"{folder.name}.zip",
            is_temp=True,
            target_client_id=target_id,
        )
        return {"selected": 1, "mode": "phone", "file": sf.to_dict()}

    @app.post("/api/dialog/pick-files")
    async def pick_files_and_share(request: Request):
        _require_localhost(request)
        body = (
            await request.json()
            if request.headers.get("content-type", "").startswith("application/json")
            else {}
        )
        target_type = body.get("target_type", "phone")
        target_id = body.get("target_id")

        paths = await asyncio.to_thread(_native_pick_files)
        if not paths:
            return {"selected": 0}

        if target_type == "pc" and target_id:
            peer = discovery.get_peer(target_id)
            if not peer:
                raise HTTPException(status_code=404, detail="Peer PC is no longer online")
            file_tuples = [
                (Path(p), Path(p).name, False) for p in paths if Path(p).is_file()
            ]
            asyncio.create_task(
                transfers.send_files_to_peer(peer.ip, peer.port, peer.name, file_tuples)
            )
            return {"selected": len(file_tuples), "mode": "pc"}

        added = []
        for p in paths:
            fp = Path(p)
            if fp.is_file():
                sf = await transfers.add_shared_file(
                    fp, original_name=fp.name, is_temp=False, target_client_id=target_id
                )
                added.append(sf.to_dict())
        return {"selected": len(added), "mode": "phone", "files": added}

    @app.post("/api/desktop/share-local-paths")
    async def share_local_paths(request: Request):
        """Handles BOTH files AND folders from Windows Explorer 'Send with AeroDrop' right-click menu."""
        _require_localhost(request)
        body = await request.json()
        paths = body.get("paths") or []
        added = []
        for p in paths:
            fp = Path(str(p))
            if fp.is_file():
                sf = await transfers.add_shared_file(fp, original_name=fp.name, is_temp=False)
                added.append(sf.to_dict())
            elif fp.is_dir():
                zip_path = await asyncio.to_thread(pack_folder_to_zip, fp, transfers.staging_dir)
                sf = await transfers.add_shared_file(
                    zip_path, original_name=f"{fp.name}.zip", is_temp=True
                )
                added.append(sf.to_dict())
        return {"ok": True, "added": len(added), "files": added}

    @app.post("/api/open-folder")
    async def open_folder(request: Request):
        _require_localhost(request)
        body = (
            await request.json()
            if request.headers.get("content-type", "").startswith("application/json")
            else {}
        )
        target_file = body.get("file_path")
        if os.name == "nt":
            if target_file and Path(target_file).exists():
                subprocess.Popen(["explorer", "/select,", str(Path(target_file))])
            else:
                os.startfile(str(cfg.ensure_save_dir()))
        return {"ok": True}

    @app.post("/api/open-file")
    async def open_file(request: Request):
        _require_localhost(request)
        body = await request.json()
        target_file = body.get("file_path")
        if not target_file or not Path(target_file).exists():
            raise HTTPException(status_code=404, detail="File not found")
        if os.name == "nt":
            os.startfile(str(Path(target_file)))
        return {"ok": True}

    # ------------------------------------------------------------------
    # Desktop Drag-and-Drop Staging (Files & Recursive Folders)
    # ------------------------------------------------------------------

    @app.post("/api/desktop/stage-upload")
    async def desktop_stage_upload(request: Request):
        _require_localhost(request)
        raw_name = unquote(request.headers.get("X-Filename", "shared_file"))
        rel_path = unquote(request.headers.get("X-Relative-Path", "")) or None
        safe_name = sanitize_filename(raw_name)
        target_type = request.headers.get("X-Target-Type", "phone")
        target_id = request.headers.get("X-Target-Id") or None

        temp_path = transfers.staging_dir / f"{uuid.uuid4().hex[:10]}_{safe_name}"
        hasher = hashlib.sha256()
        async with aiofiles.open(temp_path, "wb") as f:
            async for chunk in request.stream():
                if chunk:
                    await f.write(chunk)
                    hasher.update(chunk)

        if target_type == "pc" and target_id:
            peer = discovery.get_peer(target_id)
            if not peer:
                temp_path.unlink(missing_ok=True)
                raise HTTPException(status_code=404, detail="Target PC is offline")
            display = rel_path or safe_name
            asyncio.create_task(
                transfers.send_files_to_peer(
                    peer.ip, peer.port, peer.name, [(temp_path, display, True)]
                )
            )
            return {"ok": True, "mode": "pc", "filename": display}

        sf = await transfers.add_shared_file(
            temp_path,
            original_name=safe_name,
            is_temp=True,
            target_client_id=target_id,
            sha256=hasher.hexdigest(),
        )
        return {"ok": True, "mode": "phone", "file": sf.to_dict()}

    @app.delete("/api/shared/{file_id}")
    async def delete_shared(file_id: str, request: Request):
        _require_localhost(request)
        removed = await transfers.remove_shared_file(file_id)
        if not removed:
            raise HTTPException(status_code=404, detail="Shared file not found")
        return {"ok": True}

    @app.post("/api/shared/clear")
    async def clear_shared(request: Request):
        _require_localhost(request)
        await transfers.clear_shared_files()
        return {"ok": True}

    # ------------------------------------------------------------------
    # Incoming Offers (Accept, Accept & Always Trust, Decline)
    # ------------------------------------------------------------------

    @app.post("/api/offers/{offer_id}/accept")
    async def accept_offer(offer_id: str, request: Request):
        _require_localhost(request)
        ok = await transfers.resolve_offer(offer_id, True)
        if not ok:
            raise HTTPException(status_code=404, detail="Offer expired or not found")
        return {"ok": True}

    @app.post("/api/offers/{offer_id}/accept-trust")
    async def accept_and_trust_offer(offer_id: str, request: Request):
        _require_localhost(request)
        offer = transfers.pending_offers.get(offer_id)
        if not offer:
            raise HTTPException(status_code=404, detail="Offer expired or not found")
        if offer.sender_kind == "pc" and offer.sender_device_id:
            trust_store.trust_pc(offer.sender_device_id, offer.sender_name)
        await transfers.resolve_offer(offer_id, True)
        await notify_desktop({"type": "state_refresh"})
        return {"ok": True}

    @app.post("/api/offers/{offer_id}/decline")
    async def decline_offer(offer_id: str, request: Request):
        _require_localhost(request)
        ok = await transfers.resolve_offer(offer_id, False)
        if not ok:
            raise HTTPException(status_code=404, detail="Offer expired or not found")
        return {"ok": True}

    # ------------------------------------------------------------------
    # Clipboard / Text Drop
    # ------------------------------------------------------------------

    @app.post("/api/text/send")
    async def desktop_send_text(request: Request):
        _require_localhost(request)
        body = await request.json()
        text = str(body.get("text", "")).strip()
        if not text:
            raise HTTPException(status_code=400, detail="Text cannot be empty")
        target_pc_id = body.get("peer_id")

        if target_pc_id:
            peer = discovery.get_peer(target_pc_id)
            if not peer:
                raise HTTPException(status_code=404, detail="Peer PC offline")
            async with httpx.AsyncClient(timeout=8.0) as client:
                r = await client.post(
                    f"http://{peer.ip}:{peer.port}/api/peer/text",
                    json={"sender_name": cfg.device_name, "text": text},
                )
                r.raise_for_status()
            drop = await transfers.add_text_drop(
                text=text,
                sender_name=f"To {peer.name}",
                sender_kind="pc",
                direction="out",
                notify_phones=False,
            )
            return {"ok": True, "drop": drop.to_dict()}

        drop = await transfers.add_text_drop(
            text=text,
            sender_name=cfg.device_name,
            sender_kind="pc",
            direction="out",
            notify_phones=True,
        )
        return {"ok": True, "drop": drop.to_dict()}

    # ------------------------------------------------------------------
    # Mobile Companion API (PIN Auth, Trusted Phone Re-Auth & Resumable Uploads)
    # ------------------------------------------------------------------

    def _require_mobile_session(
        request: Request, token_query: Optional[str] = None
    ) -> DeviceSession:
        token = _extract_session_token(request, token_query)
        sess = sessions.validate(token)
        if not sess:
            raise HTTPException(
                status_code=401, detail="Session expired or revoked. Please re-pair."
            )
        return sess

    def _issue_mobile_session_response(
        response: Response, sess: DeviceSession, trusted_info: Optional[dict] = None
    ) -> dict:
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=sess.token,
            httponly=True,
            samesite="strict",
            max_age=int(SESSION_TTL_SECONDS),
            path="/",
        )
        res = {
            "ok": True,
            "token": sess.token,
            "client_id": sess.client_id,
            "device_name": sess.name,
            "kind": sess.kind,
            "pc_name": cfg.device_name,
            "version": __version__,
            "auto_accept": cfg.auto_accept_phones,
            "shared_files": transfers.list_shared_files(sess.client_id),
            "text_drops": transfers.list_text_drops()[:15],
        }
        if trusted_info:
            res["trusted"] = trusted_info
        return res

    @app.post("/api/mobile/auth")
    async def mobile_auth(request: Request, response: Response):
        if cfg.receiving_mode == "off":
            raise HTTPException(status_code=403, detail="Receiving is currently paused on PC.")

        ip = _client_ip(request)
        locked_for = rate_limiter.check_locked(ip)
        if locked_for > 0:
            raise HTTPException(
                status_code=429,
                detail=f"Too many incorrect PIN attempts. Try again in {locked_for}s.",
                headers={"Retry-After": str(locked_for)},
            )

        body = await request.json()
        pin = str(body.get("pin", "")).strip()
        if not pin or not secrets.compare_digest(cfg.pin, pin):
            lockout = rate_limiter.record_failure(ip)
            if lockout > 0:
                raise HTTPException(
                    status_code=429,
                    detail=f"Too many incorrect PIN attempts. Locked for {lockout}s.",
                    headers={"Retry-After": str(lockout)},
                )
            rem = rate_limiter.remaining_attempts(ip)
            raise HTTPException(
                status_code=401,
                detail=f"Incorrect PIN ({rem} attempt{'s' if rem != 1 else ''} remaining).",
            )

        rate_limiter.record_success(ip)
        ua = request.headers.get("user-agent", "")
        suggested_name, kind = parse_user_agent(ua)
        requested_name = str(body.get("name", "")).strip()[:40]
        device_name = requested_name or suggested_name
        client_id = uuid.uuid4().hex[:10]

        trusted_info = None
        if bool(body.get("remember", False)):
            tdev = trust_store.trust_phone(device_name, kind)
            trusted_info = {"device_id": tdev.device_id, "secret": tdev.secret}
            await notify_desktop({"type": "state_refresh"})

        sess = sessions.create(client_id=client_id, name=device_name, kind=kind, ip=ip)
        return _issue_mobile_session_response(response, sess, trusted_info)

    @app.post("/api/mobile/auth-trusted")
    async def mobile_auth_trusted(request: Request, response: Response):
        """Zero-QR auto-reconnect for a remembered trusted phone (30-day revocable secret)."""
        if cfg.receiving_mode == "off":
            raise HTTPException(status_code=403, detail="Receiving is currently paused on PC.")
        body = await request.json()
        dev_id = str(body.get("device_id", "")).strip()
        secret = str(body.get("secret", "")).strip()
        tdev = trust_store.verify_phone(dev_id, secret)
        if not tdev:
            raise HTTPException(status_code=401, detail="Trusted device revoked or expired.")
        sess = sessions.create(
            client_id=uuid.uuid4().hex[:10],
            name=tdev.name,
            kind=tdev.kind,
            ip=_client_ip(request),
        )
        return _issue_mobile_session_response(response, sess)

    @app.get("/api/mobile/info")
    async def mobile_info(
        request: Request, token: Optional[str] = Query(default=None)
    ):
        sess = _require_mobile_session(request, token)
        return {
            "pc_name": cfg.device_name,
            "version": __version__,
            "client_id": sess.client_id,
            "device_name": sess.name,
            "kind": sess.kind,
            "auto_accept": cfg.auto_accept_phones,
            "shared_files": transfers.list_shared_files(sess.client_id),
            "text_drops": transfers.list_text_drops()[:15],
        }

    @app.post("/api/mobile/offer")
    async def mobile_offer(request: Request):
        sess = _require_mobile_session(request)
        body = await request.json()
        sender_name = str(body.get("sender_name") or sess.name)[:48]
        files = body.get("files") or []

        offer = await transfers.create_offer(
            sender_name=sender_name,
            sender_kind=sess.kind,
            sender_ip=sess.ip,
            files=files,
            auto_accept=cfg.auto_accept_phones,
        )
        try:
            await asyncio.wait_for(offer.decision_event.wait(), timeout=60.0)
        except asyncio.TimeoutError:
            transfers.pending_offers.pop(offer.offer_id, None)
            return {"accepted": False, "reason": "Timed out waiting for PC"}

        if offer.decision == "accepted":
            return {
                "accepted": True,
                "offer_id": offer.offer_id,
                "upload_token": offer.upload_token,
            }
        return {"accepted": False, "reason": "Declined on Windows PC"}

    # --- Single-shot Mobile Streaming Upload ---

    @app.post("/api/mobile/upload")
    async def mobile_upload(request: Request):
        sess = _require_mobile_session(request)
        matched_offer = None
        if not cfg.auto_accept_phones:
            offer_id = request.headers.get("X-Offer-Id", "")
            token = request.headers.get("X-Transfer-Token", "")
            matched_offer = transfers.validate_offer_token(offer_id, token)
            if not matched_offer:
                raise HTTPException(status_code=403, detail="Transfer requires acceptance on PC")

        raw_name = unquote(request.headers.get("X-Filename", "upload.bin"))
        rel_path = unquote(request.headers.get("X-Relative-Path", "")) or None
        expected_size = _parse_non_negative_int(request.headers.get("X-File-Size"), "X-File-Size")
        sender_name = unquote(request.headers.get("X-Client-Name", sess.name))[:48]
        expected_sha256 = request.headers.get("X-Content-SHA256") or None

        try:
            rec = await transfers.save_stream_to_disk(
                stream_iter=request.stream(),
                filename=raw_name,
                expected_size=expected_size,
                peer_name=sender_name,
                peer_kind=sess.kind,
                expected_sha256=expected_sha256,
                relative_path=rel_path,
            )
            if matched_offer:
                transfers.mark_offer_file_completed(matched_offer)
        except InsufficientStorageError as exc:
            raise HTTPException(status_code=507, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))

        return {"ok": True, "transfer": rec.to_dict()}

    # --- Resumable Chunked Mobile Upload Protocol (Multi-GB Safe) ---

    @app.post("/api/mobile/upload/init", status_code=201)
    async def mobile_resumable_init(request: Request):
        sess = _require_mobile_session(request)
        if not cfg.auto_accept_phones:
            offer_id = request.headers.get("X-Offer-Id", "")
            token = request.headers.get("X-Transfer-Token", "")
            if not transfers.validate_offer_token(offer_id, token):
                raise HTTPException(status_code=403, detail="Transfer requires acceptance on PC")

        body = await request.json()
        filename = str(body.get("filename", "upload.bin"))
        total_size = int(body.get("size", 0) or 0)
        sender_name = str(body.get("sender_name") or sess.name)[:48]
        expected_sha = body.get("sha256") or None
        rel_path = body.get("relative_path") or None

        rec = await transfers.create_transfer(
            direction="in",
            peer_name=sender_name,
            peer_kind=sess.kind,
            filename=sanitize_filename(filename),
            size=total_size,
            status="active",
        )
        try:
            up = resumable_mgr.init_upload(
                filename=filename,
                total_size=total_size,
                peer_name=sender_name,
                peer_kind=sess.kind,
                client_id=sess.client_id,
                transfer_id=rec.transfer_id,
                save_dir=cfg.ensure_save_dir(),
                expected_sha256=expected_sha,
                relative_path=rel_path,
            )
        except InsufficientStorageError as exc:
            rec.status = "error"
            rec.error = str(exc)
            await transfers.update_transfer(rec)
            raise HTTPException(status_code=507, detail=str(exc))

        return {
            "upload_id": up.upload_id,
            "offset": up.offset,
            "chunk_size": DEFAULT_CHUNK_SIZE,
            "transfer_id": rec.transfer_id,
        }

    @app.head("/api/mobile/upload/{upload_id}")
    async def mobile_resumable_head(upload_id: str, request: Request):
        sess = _require_mobile_session(request)
        up = resumable_mgr.get(upload_id, client_id=sess.client_id)
        if not up:
            raise HTTPException(status_code=404, detail="Upload session not found")
        return Response(
            status_code=200,
            headers={
                "Upload-Offset": str(up.offset),
                "Upload-Length": str(up.total_size),
            },
        )

    @app.patch("/api/mobile/upload/{upload_id}")
    async def mobile_resumable_patch(upload_id: str, request: Request):
        sess = _require_mobile_session(request)
        expected_offset = _parse_non_negative_int(
            request.headers.get("Upload-Offset"), "Upload-Offset"
        )
        try:
            up = await resumable_mgr.append_chunk(
                upload_id, expected_offset, request.stream(), client_id=sess.client_id
            )
        except KeyError:
            raise HTTPException(status_code=404, detail="Upload session not found")
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

        rec = transfers.transfers.get(up.transfer_id)
        if rec:
            elapsed = max(0.001, time.time() - up.created_at)
            rec.transferred = up.offset
            rec.speed_bps = up.offset / elapsed
            await transfers.update_transfer(rec)

        return Response(
            content=f'{{"offset":{up.offset}}}',
            media_type="application/json",
            headers={"Upload-Offset": str(up.offset)},
        )

    @app.post("/api/mobile/upload/{upload_id}/complete")
    async def mobile_resumable_complete(upload_id: str, request: Request):
        sess = _require_mobile_session(request)
        body = (
            await request.json()
            if request.headers.get("content-type", "").startswith("application/json")
            else {}
        )
        expected_sha = body.get("sha256") or None
        up_preview = resumable_mgr.get(upload_id, client_id=sess.client_id)
        rec = transfers.transfers.get(up_preview.transfer_id) if up_preview else None

        try:
            up, final_path, digest, verified = await resumable_mgr.finalize(
                upload_id,
                save_dir=cfg.ensure_save_dir(),
                expected_sha256=expected_sha,
                client_id=sess.client_id,
            )
        except KeyError:
            raise HTTPException(status_code=404, detail="Upload session not found")
        except ValueError as exc:
            if rec:
                rec.status = "error"
                rec.error = str(exc)
                await transfers.update_transfer(rec)
            raise HTTPException(status_code=422, detail=str(exc))

        if rec:
            elapsed = max(0.001, time.time() - up.created_at)
            rec.filename = final_path.name
            rec.size = final_path.stat().st_size
            rec.transferred = rec.size
            rec.speed_bps = rec.size / elapsed
            rec.sha256 = digest
            rec.sha256_verified = verified
            rec.saved_path = str(final_path)
            rec.status = "done"
            await transfers.update_transfer(rec)

        return {"ok": True, "transfer": rec.to_dict() if rec else {"saved_path": str(final_path)}}

    # --- Mobile Shared Downloads & Text ---

    @app.get("/api/mobile/shared")
    async def mobile_shared_list(
        request: Request, token: Optional[str] = Query(default=None)
    ):
        sess = _require_mobile_session(request, token)
        return {"files": transfers.list_shared_files(sess.client_id)}

    @app.get("/api/mobile/download/{file_id}")
    async def mobile_download_file(
        file_id: str,
        request: Request,
        token: Optional[str] = Query(default=None),
        inline: bool = Query(default=False),
    ):
        sess = _require_mobile_session(request, token)
        sf = transfers.shared_files.get(file_id)
        if not sf or not sf.path.exists():
            raise HTTPException(status_code=404, detail="File no longer shared")
        if sf.target_client_id and sf.target_client_id != sess.client_id:
            raise HTTPException(status_code=403, detail="File not shared with this device")

        disposition = "inline" if inline else "attachment"
        headers = {"Content-Disposition": _content_disposition(disposition, sf.name)}
        if sf.sha256:
            headers["X-Content-SHA256"] = sf.sha256
        return FileResponse(path=str(sf.path), media_type=sf.mime, headers=headers)

    @app.get("/api/mobile/download-all")
    async def mobile_download_all_zip(
        request: Request, token: Optional[str] = Query(default=None)
    ):
        sess = _require_mobile_session(request, token)
        file_pairs = [
            (sf.path, sf.name)
            for sf in transfers.shared_files.values()
            if sf.path.exists()
            and sf.target_client_id in (None, sess.client_id)
        ]
        if not file_pairs:
            raise HTTPException(status_code=404, detail="No shared files available")

        tmp_zip = await asyncio.to_thread(_build_temp_zip, file_pairs)
        return FileResponse(
            path=str(tmp_zip),
            media_type="application/zip",
            headers={"Content-Disposition": 'attachment; filename="AeroDrop_Files.zip"'},
            background=BackgroundTask(lambda p: p.unlink(missing_ok=True), tmp_zip),
        )

    @app.post("/api/mobile/text")
    async def mobile_send_text(request: Request):
        sess = _require_mobile_session(request)
        body = await request.json()
        text = str(body.get("text", "")).strip()
        if not text:
            raise HTTPException(status_code=400, detail="Text cannot be empty")
        sender_name = str(body.get("sender_name") or sess.name)[:48]
        drop = await transfers.add_text_drop(
            text=text,
            sender_name=sender_name,
            sender_kind=sess.kind,
            direction="in",
            notify_phones=True,
        )
        return {"ok": True, "drop": drop.to_dict()}

    # ------------------------------------------------------------------
    # PC-to-PC Peer Protocol (Trusted PCs + Recursive Subfolder Preservation)
    # ------------------------------------------------------------------

    def _guard_peer_request(request: Request) -> str:
        ip = _client_ip(request)
        if cfg.receiving_mode != "everyone":
            raise HTTPException(
                status_code=403,
                detail="This PC is not currently accepting drops from nearby PCs.",
            )
        if peer_guard.is_blocked(ip):
            raise HTTPException(status_code=403, detail="This device is blocked.")
        if not peer_guard.check_rate_limit(ip):
            raise HTTPException(
                status_code=429, detail="Too many incoming requests. Please wait a minute."
            )
        return ip

    @app.post("/api/peer/offer")
    async def peer_offer(request: Request):
        ip = _guard_peer_request(request)
        body = await request.json()
        sender_id = str(body.get("sender_id") or "")[:64]
        sender_name = str(body.get("sender_name") or "Nearby PC")[:48]
        files = body.get("files") or []
        if not files:
            raise HTTPException(status_code=400, detail="No files offered")

        is_trusted = bool(sender_id and trust_store.is_trusted_pc(sender_id))
        offer = await transfers.create_offer(
            sender_name=sender_name,
            sender_kind="pc",
            sender_ip=ip,
            files=files,
            auto_accept=cfg.auto_accept_peers or is_trusted,
            sender_device_id=sender_id,
        )
        try:
            await asyncio.wait_for(offer.decision_event.wait(), timeout=60.0)
        except asyncio.TimeoutError:
            transfers.pending_offers.pop(offer.offer_id, None)
            return {"accepted": False, "reason": "Timed out waiting for acceptance"}

        if offer.decision == "accepted":
            return {
                "accepted": True,
                "offer_id": offer.offer_id,
                "upload_token": offer.upload_token,
            }
        return {"accepted": False, "reason": "Declined by recipient"}

    @app.put("/api/peer/upload/{offer_id}/{file_index}")
    async def peer_upload(offer_id: str, file_index: int, request: Request):
        token = request.headers.get("X-Transfer-Token", "")
        offer = transfers.validate_offer_token(offer_id, token)
        if not offer:
            raise HTTPException(status_code=403, detail="Invalid or expired transfer token")

        raw_name = unquote(request.headers.get("X-Filename", f"file_{file_index}"))
        rel_path = unquote(request.headers.get("X-Relative-Path", "")) or None
        expected_size = _parse_non_negative_int(request.headers.get("X-File-Size"), "X-File-Size")
        expected_sha256 = request.headers.get("X-Content-SHA256") or None

        try:
            rec = await transfers.save_stream_to_disk(
                stream_iter=request.stream(),
                filename=raw_name,
                expected_size=expected_size,
                peer_name=offer.sender_name,
                peer_kind="pc",
                expected_sha256=expected_sha256,
                relative_path=rel_path,
            )
            transfers.mark_offer_file_completed(offer)
        except InsufficientStorageError as exc:
            raise HTTPException(status_code=507, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))

        return {"ok": True, "transfer": rec.to_dict()}

    @app.post("/api/peer/text")
    async def peer_receive_text(request: Request):
        _guard_peer_request(request)
        body = await request.json()
        text = str(body.get("text", "")).strip()
        if not text:
            raise HTTPException(status_code=400, detail="Empty text")
        sender_name = str(body.get("sender_name") or "Nearby PC")[:48]
        drop = await transfers.add_text_drop(
            text=text,
            sender_name=sender_name,
            sender_kind="pc",
            direction="in",
            notify_phones=False,
        )
        return {"ok": True, "drop": drop.to_dict()}

    # ------------------------------------------------------------------
    # WebSockets
    # ------------------------------------------------------------------

    @app.websocket("/ws/desktop")
    async def ws_desktop(ws: WebSocket):
        host = ws.client.host if ws.client else ""
        if host not in ("127.0.0.1", "::1", "localhost", "testclient"):
            await ws.close(code=4003)
            return
        await ws.accept()
        desktop_sockets.add(ws)
        try:
            while True:
                msg = await ws.receive_text()
                if msg == "ping":
                    await ws.send_text("pong")
        except WebSocketDisconnect:
            pass
        finally:
            desktop_sockets.discard(ws)

    @app.websocket("/ws/mobile")
    async def ws_mobile(ws: WebSocket, token: str = Query(default="")):
        cookie_tok = ws.cookies.get(SESSION_COOKIE_NAME, "")
        sess = sessions.validate(cookie_tok or token)
        if not sess:
            await ws.close(code=4001, reason="Invalid or expired session token")
            return
        await ws.accept()

        client = MobileClient(
            client_id=sess.client_id,
            name=sess.name,
            kind=sess.kind,
            ip=sess.ip,
        )
        mobile_sockets[sess.client_id] = ws
        await transfers.register_mobile(client)
        await ws.send_json(
            {
                "type": "welcome",
                "client_id": sess.client_id,
                "name": client.name,
                "kind": client.kind,
                "pc_name": cfg.device_name,
            }
        )
        try:
            while True:
                data = await ws.receive_json()
                if data.get("type") == "rename" and data.get("name"):
                    clean = str(data["name"]).strip()[:40]
                    if clean:
                        sess.name = clean
                        await transfers.rename_mobile(sess.client_id, clean)
                elif data.get("type") == "ping":
                    sess.touch()
                    await ws.send_json({"type": "pong"})
        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        finally:
            mobile_sockets.pop(sess.client_id, None)
            await transfers.unregister_mobile(sess.client_id)

    @app.get("/api/health")
    async def health():
        return {"ok": True, "app": __app_name__, "version": __version__}

    return app
