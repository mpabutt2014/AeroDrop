"""AeroDrop Standalone Desktop App Entry Point (PyInstaller --onefile --noconsole safe)."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser

import uvicorn

from aerodrop import __app_name__, __version__
from aerodrop.config import AppConfig, CONFIG_DIR, pick_available_port
from aerodrop.server import create_app


def _ensure_streams() -> None:
    """Guard against sys.stdout/stderr being None under PyInstaller --noconsole."""
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


def _find_chromium_browser() -> str | None:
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


def main() -> None:
    _ensure_streams()

    parser = argparse.ArgumentParser(
        description=f"{__app_name__} v{__version__} — Secure Local AirDrop for Windows"
    )
    parser.add_argument("--version", action="store_true", help="Print version and exit")
    parser.add_argument("--port", type=int, default=None, help="Preferred HTTP port")
    parser.add_argument(
        "--no-window",
        action="store_true",
        help="Run server headless without opening the desktop window",
    )
    args = parser.parse_args()
    if args.version:
        print(f"{__app_name__} {__version__}")
        return

    cfg = AppConfig.load()
    port = pick_available_port(args.port or cfg.port)
    app = create_app(config=cfg, http_port=port, enable_discovery=True)

    server_config = uvicorn.Config(
        app,
        host="0.0.0.0",
        port=port,
        log_config=None,  # Safe under PyInstaller --noconsole
        access_log=False,
    )
    server = uvicorn.Server(server_config)

    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    if not _wait_for_server(port):
        print("Error: AeroDrop server failed to start.", file=sys.stderr)
        sys.exit(1)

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

    if args.no_window:
        try:
            while thread.is_alive():
                time.sleep(0.5)
        except KeyboardInterrupt:
            server.should_exit = True
            thread.join(timeout=3)
        return

    browser = _find_chromium_browser()
    if browser:
        profile_dir = CONFIG_DIR / "app_profile"
        profile_dir.mkdir(parents=True, exist_ok=True)
        proc = subprocess.Popen(
            [
                browser,
                f"--app={desktop_url}",
                "--window-size=1160,780",
                f"--user-data-dir={profile_dir}",
                "--no-first-run",
                "--no-default-browser-check",
            ]
        )
        try:
            proc.wait()
        except KeyboardInterrupt:
            proc.terminate()
        finally:
            server.should_exit = True
            thread.join(timeout=3)
    else:
        webbrowser.open(desktop_url)
        try:
            while thread.is_alive():
                time.sleep(0.5)
        except KeyboardInterrupt:
            server.should_exit = True
            thread.join(timeout=3)


if __name__ == "__main__":
    main()
