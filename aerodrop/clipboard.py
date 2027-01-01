"""Lightweight Windows Clipboard & Screenshot Watcher (zero-CPU sequence-number polling)."""

from __future__ import annotations

import asyncio
import ctypes
import os
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable, Optional


def get_clipboard_sequence() -> int:
    if os.name != "nt":
        return 0
    try:
        return int(ctypes.windll.user32.GetClipboardSequenceNumber())
    except Exception:
        return 0


def _read_clipboard_snapshot(out_dir: Path) -> Optional[dict]:
    """Read current Windows clipboard image (screenshot) or text safely."""
    if os.name != "nt":
        return None

    # 1. Check for copied image / Win+Shift+S screenshot via Pillow ImageGrab
    try:
        from PIL import Image, ImageGrab

        grabbed = ImageGrab.grabclipboard()
        if isinstance(grabbed, Image.Image):
            out_dir.mkdir(parents=True, exist_ok=True)
            ts = time.strftime("%Y%m%d_%H%M%S")
            img_path = out_dir / f"Screenshot_{ts}_{uuid.uuid4().hex[:4]}.png"
            grabbed.save(img_path, format="PNG")
            return {
                "kind": "image",
                "path": str(img_path),
                "name": img_path.name,
                "size": img_path.stat().st_size,
                "width": grabbed.width,
                "height": grabbed.height,
            }
    except Exception:
        pass

    # 2. Check for copied Unicode text via Win32 clipboard API (zero tkinter thread conflicts)
    try:
        CF_UNICODETEXT = 13
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            return None
        if not user32.OpenClipboard(None):
            return None
        try:
            handle = user32.GetClipboardData(CF_UNICODETEXT)
            if not handle:
                return None
            ptr = kernel32.GlobalLock(handle)
            if not ptr:
                return None
            try:
                text = ctypes.wstring_at(ptr).strip()
            finally:
                kernel32.GlobalUnlock(handle)
        finally:
            user32.CloseClipboard()

        if text and len(text) <= 8000:
            return {"kind": "text", "text": text, "preview": text[:140]}
    except Exception:
        pass

    return None


@dataclass
class ClipboardItem:
    item_id: str
    kind: str  # "image" | "text"
    timestamp: float
    name: Optional[str] = None
    path: Optional[str] = None
    size: int = 0
    text: Optional[str] = None
    preview: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "id": self.item_id,
            "kind": self.kind,
            "timestamp": self.timestamp,
            "name": self.name,
            "size": self.size,
            "preview": self.preview,
            "text": self.text,
        }


class ClipboardWatcher:
    """Watches Windows clipboard sequence number and emits ready-to-beam text & screenshots."""

    def __init__(self, on_item: Callable[[ClipboardItem], Awaitable[None]]) -> None:
        self._on_item = on_item
        self._dir = Path(tempfile.mkdtemp(prefix="aerodrop_clip_"))
        self._task: Optional[asyncio.Task] = None
        self._running = False
        self._last_seq = get_clipboard_sequence()
        self.latest: Optional[ClipboardItem] = None

    async def start(self) -> None:
        if self._running or os.name != "nt":
            return
        self._running = True
        self._last_seq = get_clipboard_sequence()
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            self._task = None
        try:
            import shutil

            shutil.rmtree(self._dir, ignore_errors=True)
        except Exception:
            pass

    async def _loop(self) -> None:
        while self._running:
            await asyncio.sleep(1.2)
            seq = get_clipboard_sequence()
            if seq == self._last_seq:
                continue
            self._last_seq = seq
            snap = await asyncio.to_thread(_read_clipboard_snapshot, self._dir)
            if not snap:
                continue
            item = ClipboardItem(
                item_id=uuid.uuid4().hex[:10],
                kind=snap["kind"],
                timestamp=time.time(),
                name=snap.get("name"),
                path=snap.get("path"),
                size=int(snap.get("size", 0)),
                text=snap.get("text"),
                preview=snap.get("preview"),
            )
            self.latest = item
            try:
                await self._on_item(item)
            except Exception:
                pass
