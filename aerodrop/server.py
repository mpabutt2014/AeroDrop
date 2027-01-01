"""Hardened FastAPI application for AeroDrop: session tokens, PIN lockout, SHA-256 verification, and streaming."""

from __future__ import annotations

import asyncio
import hashlib
import io
import os
import secrets
import subprocess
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
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles

from . import __app_name__, __version__
from .config import AppConfig, generate_pin, list_network_interfaces, resource_path
from .discovery import PeerDiscovery
from .qr import make_qr_svg
from .security import (
    DeviceSession,
    PinRateLimiter,
    SessionManager,
    configure_windows_firewall,
)
from .transfers import (
    MobileClient,
    TransferManager,
    parse_user_agent,
    sanitize_filename,
)

STATIC_DIR = resource_path("static")


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _is_localhost(request: Request) -> bool:
    return _client_ip(request) in ("127.0.0.1", "::1", "localhost", "testclient")


def _require_localhost(request: Request) -> None:
    if not _is_localhost(request):
        raise HTTPException(status_code=403, detail="Desktop API is local-only")


def _extract_bearer(request: Request, token_query: Optional[str] = None) -> Optional[str]:
    auth = request.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return request.headers.get("X-AeroDrop-Token") or token_query


def _native_pick_files() -> List[str]:
    """Open a native Windows file picker for zero-copy multi-file selection."""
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


def _native_pick_folder(initial_dir: str) -> Optional[str]:
    """Open a native Windows folder picker for changing save directory."""
    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        chosen = filedialog.askdirectory(
            title="Choose AeroDrop Save Folder", initialdir=initial_dir
        )
        root.destroy()
        return chosen or None
    except Exception:
        return None


def create_app(
    config: Optional[AppConfig] = None,
    http_port: Optional[int] = None,
    enable_discovery: bool = True,
) -> FastAPI:
    cfg = config or AppConfig.load()
    port = http_port or cfg.port

    rate_limiter = PinRateLimiter()
    sessions = SessionManager()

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

    discovery = PeerDiscovery(cfg, port, on_peers_changed)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if enable_discovery:
            await discovery.start()
        try:
            yield
        finally:
            if enable_discovery:
                await discovery.stop()
            transfers.cleanup()

    app = FastAPI(title=__app_name__, version=__version__, lifespan=lifespan)
    app.state.config = cfg
    app.state.transfers = transfers
    app.state.discovery = discovery
    app.state.sessions = sessions
    app.state.rate_limiter = rate_limiter
    app.state.port = port

    # --- Security Headers Middleware ---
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
    # Pages (Desktop & Mobile Companion)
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

    # ------------------------------------------------------------------
    # Desktop State, Settings, Security & QR (Localhost Only)
    # ------------------------------------------------------------------

    def _build_pairing_info() -> dict:
        ip = cfg.active_ip()
        mobile_url = f"http://{ip}:{port}/mobile?pin={cfg.pin}"
        manual_url = f"http://{ip}:{port}/mobile"
        return {
            "ip": ip,
            "port": port,
            "pin": cfg.pin,
            "mobile_url": mobile_url,
            "manual_url": manual_url,
            "qr_svg": make_qr_svg(mobile_url),
            "adapters": list_network_interfaces(),
        }

    @app.get("/api/state")
    async def get_state(request: Request):
        _require_localhost(request)
        return {
            "app": __app_name__,
            "version": __version__,
            "device": {
                "id": cfg.device_id,
                "name": cfg.device_name,
                "save_dir": cfg.save_dir,
                "auto_accept_phones": cfg.auto_accept_phones,
                "auto_accept_peers": cfg.auto_accept_peers,
                "sound_enabled": cfg.sound_enabled,
                "theme": cfg.theme,
                "preferred_ip": cfg.preferred_ip,
            },
            "security": {
                "mode": "Hardened Token + SHA-256",
                "active_sessions": sessions.active_count(),
                "pin_lockout_max": rate_limiter.max_failures,
            },
            "pairing": _build_pairing_info(),
            "peers": discovery.list_peers(),
            "phones": transfers.list_mobile_clients(),
            "shared_files": transfers.list_shared_files(),
            "transfers": transfers.list_transfers(),
            "pending_offers": [o.to_dict() for o in transfers.pending_offers.values()],
            "text_drops": transfers.list_text_drops(),
        }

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
        if "sound_enabled" in body:
            cfg.sound_enabled = bool(body["sound_enabled"])
        if "theme" in body and body["theme"] in ("dark", "light"):
            cfg.theme = body["theme"]
        if "preferred_ip" in body:
            cfg.preferred_ip = str(body["preferred_ip"]).strip()
        cfg.save()
        await notify_desktop({"type": "state_refresh"})
        return {"ok": True, "pairing": _build_pairing_info()}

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
        return {"ok": True, "pairing": _build_pairing_info()}

    @app.post("/api/phones/{client_id}/revoke")
    async def revoke_phone(client_id: str, request: Request):
        """Immediately disconnect and revoke session token for a paired phone."""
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

    @app.post("/api/firewall/setup")
    async def setup_firewall(request: Request):
        _require_localhost(request)
        ok, message = await asyncio.to_thread(configure_windows_firewall)
        return {"ok": ok, "message": message}

    @app.post("/api/dialog/pick-folder")
    async def pick_folder(request: Request):
        _require_localhost(request)
        chosen = await asyncio.to_thread(_native_pick_folder, cfg.save_dir)
        if chosen:
            cfg.save_dir = chosen
            cfg.ensure_save_dir()
            cfg.save()
            await notify_desktop({"type": "state_refresh"})
        return {"path": chosen}

    @app.post("/api/dialog/pick-files")
    async def pick_files_and_share(request: Request):
        """Zero-copy native file selection for sharing to phones or sending to a PC."""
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
    # Desktop Drag-and-Drop Staging
    # ------------------------------------------------------------------

    @app.post("/api/desktop/stage-upload")
    async def desktop_stage_upload(request: Request):
        _require_localhost(request)
        raw_name = unquote(request.headers.get("X-Filename", "shared_file"))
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
            asyncio.create_task(
                transfers.send_files_to_peer(
                    peer.ip, peer.port, peer.name, [(temp_path, safe_name, True)]
                )
            )
            return {"ok": True, "mode": "pc", "filename": safe_name}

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
    # Incoming Offers (Accept / Decline)
    # ------------------------------------------------------------------

    @app.post("/api/offers/{offer_id}/accept")
    async def accept_offer(offer_id: str, request: Request):
        _require_localhost(request)
        ok = await transfers.resolve_offer(offer_id, True)
        if not ok:
            raise HTTPException(status_code=404, detail="Offer expired or not found")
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
    # Hardened Mobile Companion API (PIN Exchange -> Ephemeral Session Token)
    # ------------------------------------------------------------------

    def _require_mobile_session(
        request: Request, token_query: Optional[str] = None
    ) -> DeviceSession:
        token = _extract_bearer(request, token_query)
        sess = sessions.validate(token)
        if not sess:
            raise HTTPException(
                status_code=401, detail="Session expired or revoked. Please re-pair."
            )
        return sess

    @app.post("/api/mobile/auth")
    async def mobile_auth(request: Request):
        """Exchange the 6-digit PIN once for an ephemeral 256-bit bearer session token."""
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

        sess = sessions.create(client_id=client_id, name=device_name, kind=kind, ip=ip)
        return {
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

    @app.post("/api/mobile/upload")
    async def mobile_upload(request: Request):
        """High-speed raw streaming upload authenticated via short-lived session token."""
        sess = _require_mobile_session(request)
        if not cfg.auto_accept_phones:
            offer_id = request.headers.get("X-Offer-Id", "")
            token = request.headers.get("X-Transfer-Token", "")
            if not transfers.validate_offer_token(offer_id, token):
                raise HTTPException(
                    status_code=403, detail="Transfer requires acceptance on PC"
                )

        raw_name = unquote(request.headers.get("X-Filename", "upload.bin"))
        expected_size = int(request.headers.get("X-File-Size", "0") or 0)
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
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))

        return {"ok": True, "transfer": rec.to_dict()}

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
        encoded_name = quote(sf.name, safe="")
        headers = {
            "Content-Disposition": f"{disposition}; filename=\"{sf.name}\"; filename*=UTF-8''{encoded_name}"
        }
        if sf.sha256:
            headers["X-Content-SHA256"] = sf.sha256
        return FileResponse(path=str(sf.path), media_type=sf.mime, headers=headers)

    @app.get("/api/mobile/download-all")
    async def mobile_download_all_zip(
        request: Request, token: Optional[str] = Query(default=None)
    ):
        sess = _require_mobile_session(request, token)
        files = [
            sf
            for sf in transfers.shared_files.values()
            if sf.path.exists()
            and sf.target_client_id in (None, sess.client_id)
        ]
        if not files:
            raise HTTPException(status_code=404, detail="No shared files available")

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
            used_names: set[str] = set()
            for sf in files:
                arcname = sf.name
                if arcname in used_names:
                    arcname = f"{sf.file_id}_{arcname}"
                used_names.add(arcname)
                zf.write(sf.path, arcname=arcname)
        buf.seek(0)
        return StreamingResponse(
            buf,
            media_type="application/zip",
            headers={"Content-Disposition": 'attachment; filename="AeroDrop_Files.zip"'},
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
    # PC-to-PC Peer Protocol (Offer + SHA-256 Verified Stream)
    # ------------------------------------------------------------------

    @app.post("/api/peer/offer")
    async def peer_offer(request: Request):
        body = await request.json()
        sender_name = str(body.get("sender_name") or "Nearby PC")[:48]
        files = body.get("files") or []
        if not files:
            raise HTTPException(status_code=400, detail="No files offered")

        offer = await transfers.create_offer(
            sender_name=sender_name,
            sender_kind="pc",
            sender_ip=_client_ip(request),
            files=files,
            auto_accept=cfg.auto_accept_peers,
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
        expected_size = int(request.headers.get("X-File-Size", "0") or 0)
        expected_sha256 = request.headers.get("X-Content-SHA256") or None

        try:
            rec = await transfers.save_stream_to_disk(
                stream_iter=request.stream(),
                filename=raw_name,
                expected_size=expected_size,
                peer_name=offer.sender_name,
                peer_kind="pc",
                expected_sha256=expected_sha256,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))

        return {"ok": True, "transfer": rec.to_dict()}

    @app.post("/api/peer/text")
    async def peer_receive_text(request: Request):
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
    # WebSockets (Desktop Localhost & Token-Authenticated Mobile)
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
        sess = sessions.validate(token)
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
