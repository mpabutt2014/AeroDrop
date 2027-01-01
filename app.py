"""AeroDrop v2.0 Desktop Entry Point: Single-Instance Mutex, System Tray, and Explorer --send Integration."""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path
from typing import List, Optional

import uvicorn

from aerodrop import __app_name__, __version__
from aerodrop.config import (
    AppConfig,
    CONFIG_DIR,
    INSTANCE_FILE,
    pick_available_port,
    resource_path,
)
from aerodrop.server import create_app


def _ensure_streams() -> None:
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


def _find_chromium_browser() -> Optional[str]:
    candidates = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ]
    for path in candidates:
        if os.path.exists(path):
            return path
    return shutil.which("msedge") or shutil.which("chrome")


def _wait_for_server(port: int, timeout: float = 12.0) -> bool:
    deadline = time.monotonic() + timeout
    url = f"http://127.0.0.1:{port}/api/health"
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=0.6) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.15)
    return False


def _detect_running_instance() -> Optional[int]:
    """Return active port if another AeroDrop instance is already alive on localhost."""
    if not INSTANCE_FILE.exists():
        return None
    try:
        info = json.loads(INSTANCE_FILE.read_text(encoding="utf-8"))
        port = int(info.get("port", 0))
        if port > 0:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=0.6) as r:
                if r.status == 200:
                    return port
    except Exception:
        pass
    return None


def _forward_send_files(port: int, paths: List[str]) -> None:
    valid = [str(Path(p).resolve()) for p in paths if Path(p).is_file()]
    if not valid:
        return
    data = json.dumps({"paths": valid}).encode("utf-8")
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/desktop/share-local-paths",
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=4.0):
            pass
    except Exception:
        pass


def _open_desktop_window(port: int) -> Optional[subprocess.Popen]:
    desktop_url = f"http://127.0.0.1:{port}/desktop"
    browser = _find_chromium_browser()
    if browser:
        profile_dir = CONFIG_DIR / "app_profile"
        profile_dir.mkdir(parents=True, exist_ok=True)
        return subprocess.Popen(
            [
                browser,
                f"--app={desktop_url}",
                "--window-size=1180,790",
                f"--user-data-dir={profile_dir}",
                "--no-first-run",
                "--no-default-browser-check",
            ]
        )
    webbrowser.open(desktop_url)
    return None


def _acquire_single_instance_mutex():
    """Acquire Windows Named Mutex to prevent conflicting duplicate AeroDrop servers."""
    if os.name != "nt":
        return None, True
    try:
        handle = ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\AeroDropSingleInstanceV2")
        already_exists = ctypes.windll.kernel32.GetLastError() == 183  # ERROR_ALREADY_EXISTS
        return handle, not already_exists
    except Exception:
        return None, True


def _load_tray_image():
    from PIL import Image

    for candidate in (
        resource_path("assets/aerodrop.png"),
        Path(sys.executable).resolve().parent / "aerodrop.ico",
        resource_path("assets/aerodrop.ico"),
    ):
        if candidate.exists():
            try:
                return Image.open(candidate).convert("RGBA").resize((64, 64))
            except Exception:
                continue
    return Image.new("RGBA", (64, 64), (56, 189, 248, 255))


def main() -> None:
    _ensure_streams()

    parser = argparse.ArgumentParser(
        description=f"{__app_name__} v{__version__} — Secure Local & Direct-Mode AirDrop for Windows"
    )
    parser.add_argument("--version", action="store_true", help="Print version and exit")
    parser.add_argument("--port", type=int, default=None, help="Preferred HTTP port")
    parser.add_argument(
        "--send",
        nargs="+",
        default=None,
        help="Add local file(s) immediately to the Share Queue (used by Explorer right-click)",
    )
    parser.add_argument(
        "--no-window",
        action="store_true",
        help="Run server headless without opening the desktop window",
    )
    args = parser.parse_args()
    if args.version:
        print(f"{__app_name__} {__version__}")
        return

    # Single-instance check (skip when user explicitly requested a custom --port for testing)
    mutex_handle = None
    if args.port is None:
        mutex_handle, is_first = _acquire_single_instance_mutex()
        if not is_first:
            existing_port = _detect_running_instance()
            if existing_port:
                if args.send:
                    _forward_send_files(existing_port, args.send)
                if not args.no_window:
                    _open_desktop_window(existing_port)
                return

    cfg = AppConfig.load()
    port = pick_available_port(args.port or cfg.port)
    app = create_app(config=cfg, http_port=port, enable_discovery=True)

    server_config = uvicorn.Config(
        app,
        host="0.0.0.0",
        port=port,
        log_config=None,
        access_log=False,
    )
    server = uvicorn.Server(server_config)

    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    if not _wait_for_server(port):
        print("Error: AeroDrop server failed to start.", file=sys.stderr)
        sys.exit(1)

    # Record active instance port for single-instance handoff
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    try:
        INSTANCE_FILE.write_text(
            json.dumps({"pid": os.getpid(), "port": port}), encoding="utf-8"
        )
    except OSError:
        pass

    if args.send:
        _forward_send_files(port, args.send)

    lan_ip = cfg.active_ip()
    desktop_url = f"http://127.0.0.1:{port}/desktop"
    mobile_url = f"http://{lan_ip}:{port}/mobile?pin={cfg.pin}"

    print("=" * 56)
    print(f"  {__app_name__} v{__version__} running for '{cfg.device_name}'")
    print(f"  Desktop App : {desktop_url}")
    print(f"  Mobile Link : {mobile_url}")
    print(f"  Pairing PIN : {cfg.pin}")
    print(f"  Save Folder : {cfg.save_dir}")
    print("=" * 56)

    def _shutdown() -> None:
        server.should_exit = True
        thread.join(timeout=4)
        try:
            if INSTANCE_FILE.exists():
                cur = json.loads(INSTANCE_FILE.read_text(encoding="utf-8"))
                if cur.get("pid") == os.getpid():
                    INSTANCE_FILE.unlink(missing_ok=True)
        except Exception:
            pass
        if mutex_handle and os.name == "nt":
            try:
                ctypes.windll.kernel32.CloseHandle(mutex_handle)
            except Exception:
                pass

    if args.no_window:
        try:
            while thread.is_alive():
                time.sleep(0.5)
        except KeyboardInterrupt:
            pass
        finally:
            _shutdown()
        return

    # Launch main desktop window
    proc = _open_desktop_window(port)

    # If System Tray mode is enabled and pystray is available, keep running cleanly in tray!
    tray_started = False
    if cfg.tray_enabled and os.name == "nt":
        try:
            import pystray

            def _on_open(icon, item):
                _open_desktop_window(port)

            def _on_downloads(icon, item):
                os.startfile(str(cfg.ensure_save_dir()))

            def _on_quit(icon, item):
                icon.stop()

            menu = pystray.Menu(
                pystray.MenuItem("Open AeroDrop", _on_open, default=True),
                pystray.MenuItem("Open Downloads Folder", _on_downloads),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("Quit AeroDrop", _on_quit),
            )
            tray_icon = pystray.Icon(
                __app_name__,
                _load_tray_image(),
                f"{__app_name__} v{__version__} — Ready on Wi-Fi",
                menu,
            )
            tray_started = True
            tray_icon.run()
        except Exception:
            tray_started = False

    if not tray_started:
        try:
            if proc:
                proc.wait()
            else:
                while thread.is_alive():
                    time.sleep(0.5)
        except KeyboardInterrupt:
            if proc:
                proc.terminate()

    _shutdown()


if __name__ == "__main__":
    main()
