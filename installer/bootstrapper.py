"""AeroDrop Single-Window Standalone Runner & One-Time Installer.

First run:
  - Elevates once via UAC to install into C:\\Program Files\\AeroDrop
    (automatically falls back to %LOCALAPPDATA%\\AeroDrop if UAC is declined).
  - Uncompresses the bundled AeroDropApp runtime once (fast subsequent launches).
  - Checks and auto-installs missing browser/WebView2 runtime if needed.
  - Configures Private Wi-Fi Windows Firewall rules, Start Menu/Desktop shortcuts,
    and Windows Installed Apps (Uninstall) registration — all in ONE single window.
  - Launches AeroDrop de-elevated so Explorer drag-and-drop works immediately.

Subsequent runs:
  - Detects existing matching installation and launches AeroDropApp.exe immediately
    with zero UAC prompts and zero re-extraction.
"""

from __future__ import annotations

import argparse
import ctypes
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import zipfile
from pathlib import Path
from typing import Callable, Optional

from aerodrop import __app_name__, __version__

PROGRAM_FILES_DIR = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / __app_name__
LOCAL_APP_DIR = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))) / __app_name__
APP_EXE_NAME = "AeroDropApp.exe"
RUNNER_EXE_NAME = "AeroDrop.exe"
PAYLOAD_ZIP_NAME = "aerodrop_payload.zip"
VERSION_FILE_NAME = "version.txt"

WEBVIEW2_BOOTSTRAPPER_URL = "https://go.microsoft.com/fwlink/p/?LinkId=2124703"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _ensure_streams() -> None:
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


def _bundle_root() -> Path:
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))


def payload_zip_path() -> Path:
    bundled = _bundle_root() / PAYLOAD_ZIP_NAME
    if bundled.exists():
        return bundled
    return Path(__file__).resolve().parent.parent / "build" / PAYLOAD_ZIP_NAME


def icon_path() -> Path:
    bundled = _bundle_root() / "assets" / "aerodrop.ico"
    if bundled.exists():
        return bundled
    return Path(__file__).resolve().parent.parent / "assets" / "aerodrop.ico"


def is_admin() -> bool:
    if os.name != "nt":
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def find_existing_install() -> Optional[Path]:
    """Return install directory if AeroDropApp.exe is installed and matches current version."""
    for candidate in (PROGRAM_FILES_DIR, LOCAL_APP_DIR):
        app_exe = candidate / APP_EXE_NAME
        ver_file = candidate / VERSION_FILE_NAME
        if app_exe.exists() and ver_file.exists():
            try:
                if ver_file.read_text(encoding="utf-8").strip() == __version__:
                    return candidate
            except OSError:
                continue
    return None


def detect_browser_or_runtime() -> tuple[bool, str]:
    """Check whether Edge, Chrome, or WebView2 runtime is present for desktop UI."""
    candidates = [
        ("Microsoft Edge", r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        ("Microsoft Edge", r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
        ("Google Chrome", r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
        ("Google Chrome", r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
    ]
    for label, path in candidates:
        if os.path.exists(path):
            return True, label
    found = shutil.which("msedge") or shutil.which("chrome")
    if found:
        return True, Path(found).name
    return False, ""


def install_missing_runtime(progress_cb: Callable[[str], None]) -> tuple[bool, str]:
    """Download and silently install Microsoft Edge WebView2 / Edge if no Chromium browser exists."""
    ok, label = detect_browser_or_runtime()
    if ok:
        return True, f"{label} ready"

    # Try winget first for Microsoft Edge, otherwise download official WebView2 bootstrapper
    if shutil.which("winget"):
        progress_cb("Installing Microsoft Edge runtime via winget...")
        try:
            res = subprocess.run(
                [
                    "winget",
                    "install",
                    "--id",
                    "Microsoft.Edge",
                    "--silent",
                    "--accept-package-agreements",
                    "--accept-source-agreements",
                ],
                capture_output=True,
                text=True,
                timeout=180,
                creationflags=CREATE_NO_WINDOW,
            )
            if res.returncode == 0:
                return True, "Microsoft Edge installed"
        except Exception:
            pass

    progress_cb("Downloading Microsoft WebView2 Runtime...")
    tmp_setup = Path(tempfile.gettempdir()) / "MicrosoftEdgeWebview2Setup.exe"
    try:
        urllib.request.urlretrieve(WEBVIEW2_BOOTSTRAPPER_URL, tmp_setup)
        progress_cb("Installing Microsoft WebView2 Runtime...")
        subprocess.run(
            [str(tmp_setup), "/silent", "/install"],
            check=False,
            timeout=180,
            creationflags=CREATE_NO_WINDOW,
        )
        return True, "WebView2 Runtime installed"
    except Exception as exc:
        return False, f"Browser runtime check skipped ({exc})"
    finally:
        tmp_setup.unlink(missing_ok=True)


def extract_payload(
    zip_file: Path,
    target_dir: Path,
    progress_cb: Callable[[float, str], None],
) -> None:
    """Safely extract bundled AeroDropApp payload into target_dir with progress."""
    if not zip_file.exists():
        raise FileNotFoundError(f"Bundled payload not found: {zip_file}")

    target_dir.mkdir(parents=True, exist_ok=True)

    # Stop any running AeroDropApp instance before overwriting binaries
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/IM", APP_EXE_NAME],
            capture_output=True,
            creationflags=CREATE_NO_WINDOW,
        )

    with zipfile.ZipFile(zip_file, "r") as zf:
        members = zf.infolist()
        total = max(1, len(members))
        resolved_root = target_dir.resolve()

        for idx, member in enumerate(members, start=1):
            # Guard against zip-slip path traversal
            dest = (target_dir / member.filename).resolve()
            if not str(dest).startswith(str(resolved_root)):
                raise ValueError(f"Unsafe archive entry: {member.filename}")

            if member.is_dir():
                dest.mkdir(parents=True, exist_ok=True)
            else:
                dest.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(member, "r") as src, open(dest, "wb") as dst:
                    shutil.copyfileobj(src, dst, length=256 * 1024)

            if idx == total or idx % 8 == 0:
                progress_cb(idx / total, f"Extracting files ({idx}/{total})...")

    # Copy runner executable into install dir so shortcuts & uninstall work standalone
    if getattr(sys, "frozen", False):
        current_exe = Path(sys.executable).resolve()
        installed_runner = (target_dir / RUNNER_EXE_NAME).resolve()
        if current_exe != installed_runner:
            try:
                shutil.copy2(current_exe, installed_runner)
            except OSError:
                pass

    # Copy icon for shortcuts & Add/Remove Programs
    ico_src = icon_path()
    if ico_src.exists():
        try:
            shutil.copy2(ico_src, target_dir / "aerodrop.ico")
        except OSError:
            pass

    (target_dir / VERSION_FILE_NAME).write_text(__version__, encoding="utf-8")


def configure_firewall_silent() -> tuple[bool, str]:
    """Configure Windows Defender Firewall Private-network rules when already elevated."""
    if os.name != "nt" or not is_admin():
        return False, "Skipped (non-admin per-user install)"
    cmds = [
        ["netsh", "advfirewall", "firewall", "delete", "rule", 'name=AeroDrop HTTP (Private)'],
        ["netsh", "advfirewall", "firewall", "delete", "rule", 'name=AeroDrop Discovery UDP (Private)'],
        [
            "netsh", "advfirewall", "firewall", "add", "rule",
            "name=AeroDrop HTTP (Private)", "dir=in", "action=allow",
            "protocol=TCP", "localport=53317-53340", "profile=private", "enable=yes",
        ],
        [
            "netsh", "advfirewall", "firewall", "add", "rule",
            "name=AeroDrop Discovery UDP (Private)", "dir=in", "action=allow",
            "protocol=UDP", "localport=53318", "profile=private", "enable=yes",
        ],
    ]
    for cmd in cmds:
        subprocess.run(cmd, capture_output=True, creationflags=CREATE_NO_WINDOW)
    return True, "Private Wi-Fi Firewall configured"


def create_shortcuts_and_registry(target_dir: Path, system_wide: bool) -> None:
    """Create Desktop & Start Menu shortcuts and register Windows Uninstall entry."""
    if os.name != "nt":
        return

    launch_target = (
        target_dir / RUNNER_EXE_NAME
        if (target_dir / RUNNER_EXE_NAME).exists()
        else target_dir / APP_EXE_NAME
    )
    ico_file = target_dir / "aerodrop.ico"

    start_menu = (
        Path(os.environ.get("ProgramData", r"C:\ProgramData"))
        / "Microsoft" / "Windows" / "Start Menu" / "Programs"
        if system_wide
        else Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming")))
        / "Microsoft" / "Windows" / "Start Menu" / "Programs"
    )
    desktop = Path.home() / "Desktop"

    shortcuts = [
        start_menu / f"{__app_name__}.lnk",
        desktop / f"{__app_name__}.lnk",
    ]
    ps_lines = ["$ws = New-Object -ComObject WScript.Shell"]
    for lnk in shortcuts:
        lnk.parent.mkdir(parents=True, exist_ok=True)
        ps_lines.append(f'$s = $ws.CreateShortcut("{lnk}")')
        ps_lines.append(f'$s.TargetPath = "{launch_target}"')
        ps_lines.append(f'$s.WorkingDirectory = "{target_dir}"')
        ps_lines.append(f'$s.Description = "AeroDrop — Local AirDrop for Windows"')
        if ico_file.exists():
            ps_lines.append(f'$s.IconLocation = "{ico_file}"')
        ps_lines.append("$s.Save()")

    subprocess.run(
        ["powershell", "-NoProfile", "-Command", "; ".join(ps_lines)],
        capture_output=True,
        creationflags=CREATE_NO_WINDOW,
    )

    # Register in Windows Settings -> Installed Apps
    try:
        import winreg

        hive = winreg.HKEY_LOCAL_MACHINE if system_wide else winreg.HKEY_CURRENT_USER
        key_path = rf"Software\Microsoft\Windows\CurrentVersion\Uninstall\{__app_name__}"
        total_kb = sum(f.stat().st_size for f in target_dir.rglob("*") if f.is_file()) // 1024

        with winreg.CreateKey(hive, key_path) as key:
            winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, __app_name__)
            winreg.SetValueEx(key, "DisplayVersion", 0, winreg.REG_SZ, __version__)
            winreg.SetValueEx(key, "Publisher", 0, winreg.REG_SZ, "mpabutt2014")
            winreg.SetValueEx(key, "InstallLocation", 0, winreg.REG_SZ, str(target_dir))
            winreg.SetValueEx(
                key,
                "UninstallString",
                0,
                winreg.REG_SZ,
                f'"{launch_target}" --uninstall',
            )
            if ico_file.exists():
                winreg.SetValueEx(key, "DisplayIcon", 0, winreg.REG_SZ, str(ico_file))
            winreg.SetValueEx(key, "EstimatedSize", 0, winreg.REG_DWORD, int(total_kb))
            winreg.SetValueEx(key, "NoModify", 0, winreg.REG_DWORD, 1)
            winreg.SetValueEx(key, "NoRepair", 0, winreg.REG_DWORD, 1)
    except Exception:
        pass


def perform_uninstall(target_dir: Optional[Path] = None) -> None:
    """Cleanly remove installed AeroDrop files, shortcuts, firewall rules, and registry keys."""
    dirs_to_clean = [target_dir] if target_dir else [PROGRAM_FILES_DIR, LOCAL_APP_DIR]
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/IM", APP_EXE_NAME],
            capture_output=True,
            creationflags=CREATE_NO_WINDOW,
        )
        if is_admin():
            for rule in ("AeroDrop HTTP (Private)", "AeroDrop Discovery UDP (Private)"):
                subprocess.run(
                    ["netsh", "advfirewall", "firewall", "delete", "rule", f"name={rule}"],
                    capture_output=True,
                    creationflags=CREATE_NO_WINDOW,
                )

        for lnk in (
            Path.home() / "Desktop" / f"{__app_name__}.lnk",
            Path(os.environ.get("ProgramData", r"C:\ProgramData"))
            / "Microsoft" / "Windows" / "Start Menu" / "Programs" / f"{__app_name__}.lnk",
            Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming")))
            / "Microsoft" / "Windows" / "Start Menu" / "Programs" / f"{__app_name__}.lnk",
        ):
            try:
                lnk.unlink(missing_ok=True)
            except OSError:
                pass

        try:
            import winreg

            for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                try:
                    winreg.DeleteKey(
                        hive,
                        rf"Software\Microsoft\Windows\CurrentVersion\Uninstall\{__app_name__}",
                    )
                except OSError:
                    pass
        except Exception:
            pass

    for d in dirs_to_clean:
        if d and d.exists():
            shutil.rmtree(d, ignore_errors=True)


def launch_installed_app(install_dir: Path, passthrough_args: list[str], de_elevate: bool) -> None:
    """Launch AeroDropApp.exe — de-elevated via explorer.exe after UAC install so drag-and-drop works."""
    app_exe = install_dir / APP_EXE_NAME
    if not app_exe.exists():
        raise FileNotFoundError(f"Installed executable missing: {app_exe}")

    if os.name == "nt" and de_elevate and is_admin() and not passthrough_args:
        # Launching via explorer.exe runs AeroDropApp at normal Medium integrity
        # so Windows UIPI allows dragging files from Explorer into AeroDrop!
        subprocess.Popen(["explorer.exe", str(app_exe)])
    else:
        subprocess.Popen(
            [str(app_exe), *passthrough_args],
            cwd=str(install_dir),
            creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
        )


def request_uac_elevation(target_dir: Path) -> bool:
    """Re-launch this runner elevated once to install into Program Files. Returns True if launched."""
    if os.name != "nt":
        return False
    if getattr(sys, "frozen", False):
        exe = sys.executable
        params = f'--install-to "{target_dir}"'
    else:
        exe = sys.executable
        params = f'"{Path(__file__).resolve()}" --install-to "{target_dir}"'

    rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, params, None, 1)
    return rc > 32


def run_single_window_installer(
    target_dir: Path,
    passthrough_args: list[str],
    auto_launch: bool = True,
) -> int:
    """Display one sleek dark setup window that extracts, checks runtimes, configures firewall, and launches."""
    import tkinter as tk
    from tkinter import ttk

    root = tk.Tk()
    root.title(f"{__app_name__} Setup")
    root.configure(bg="#091122")
    root.resizable(False, False)

    win_w, win_h = 560, 360
    sx = max(0, (root.winfo_screenwidth() - win_w) // 2)
    sy = max(0, (root.winfo_screenheight() - win_h) // 2)
    root.geometry(f"{win_w}x{win_h}+{sx}+{sy}")

    ico = icon_path()
    if ico.exists():
        try:
            root.iconbitmap(str(ico))
        except Exception:
            pass

    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except Exception:
        pass
    style.configure(
        "Aero.Horizontal.TProgressbar",
        troughcolor="#16223d",
        background="#38bdf8",
        bordercolor="#16223d",
        lightcolor="#38bdf8",
        darkcolor="#6366f1",
        thickness=10,
    )

    frame = tk.Frame(root, bg="#091122", padx=28, pady=24)
    frame.pack(fill="both", expand=True)

    tk.Label(
        frame,
        text=f"{__app_name__}  v{__version__}",
        font=("Segoe UI", 18, "bold"),
        fg="#f1f5f9",
        bg="#091122",
        anchor="w",
    ).pack(fill="x")

    sub_lbl = tk.Label(
        frame,
        text=f"Installing once to {target_dir}",
        font=("Segoe UI", 10),
        fg="#94a3b8",
        bg="#091122",
        anchor="w",
    )
    sub_lbl.pack(fill="x", pady=(3, 18))

    step_texts = [
        "Extract application bundle to install folder",
        "Verify browser & WebView2 runtime extensions",
        "Configure Windows Firewall & desktop shortcuts",
        "Launch AeroDrop",
    ]
    step_labels = []
    for text in step_texts:
        lbl = tk.Label(
            frame,
            text=f"○  {text}",
            font=("Segoe UI", 11),
            fg="#64748b",
            bg="#091122",
            anchor="w",
        )
        lbl.pack(fill="x", pady=5)
        step_labels.append(lbl)

    progress_var = tk.DoubleVar(value=0.0)
    bar = ttk.Progressbar(
        frame,
        variable=progress_var,
        maximum=100.0,
        style="Aero.Horizontal.TProgressbar",
    )
    bar.pack(fill="x", pady=(18, 8))

    status_lbl = tk.Label(
        frame,
        text="Preparing installation...",
        font=("Segoe UI", 10),
        fg="#38bdf8",
        bg="#091122",
        anchor="w",
    )
    status_lbl.pack(fill="x")

    result_code = {"code": 0}

    def ui(fn):
        try:
            root.after(0, fn)
        except Exception:
            pass

    def mark_step(index: int, state: str, detail: Optional[str] = None) -> None:
        base = step_texts[index]
        text = f"{base} — {detail}" if detail else base
        if state == "active":
            ui(lambda: step_labels[index].config(text=f"◉  {text}", fg="#38bdf8"))
        elif state == "done":
            ui(lambda: step_labels[index].config(text=f"✓  {text}", fg="#34d399"))
        elif state == "warn":
            ui(lambda: step_labels[index].config(text=f"!  {text}", fg="#fbbf24"))

    def set_status(msg: str, pct: Optional[float] = None) -> None:
        def _upd():
            status_lbl.config(text=msg)
            if pct is not None:
                progress_var.set(pct)
        ui(_upd)

    def worker() -> None:
        try:
            # Step 1: Extract payload
            mark_step(0, "active")
            extract_payload(
                payload_zip_path(),
                target_dir,
                lambda frac, msg: set_status(msg, 10.0 + frac * 50.0),
            )
            mark_step(0, "done", str(target_dir))

            # Step 2: Check / install missing browser runtime
            mark_step(1, "active")
            set_status("Checking browser & WebView2 extensions...", 66.0)
            rt_ok, rt_msg = install_missing_runtime(lambda m: set_status(m, 72.0))
            mark_step(1, "done" if rt_ok else "warn", rt_msg)

            # Step 3: Firewall + Shortcuts + Uninstall Registry
            mark_step(2, "active")
            set_status("Configuring Firewall & creating shortcuts...", 84.0)
            fw_ok, fw_msg = configure_firewall_silent()
            system_wide = target_dir == PROGRAM_FILES_DIR and is_admin()
            create_shortcuts_and_registry(target_dir, system_wide=system_wide)
            mark_step(2, "done", fw_msg if fw_ok else "Shortcuts created")

            # Step 4: Launch AeroDrop de-elevated
            mark_step(3, "active")
            set_status("Starting AeroDrop...", 96.0)
            if auto_launch:
                launch_installed_app(target_dir, passthrough_args, de_elevate=True)
            mark_step(3, "done", "Running!")
            set_status("Installation complete!", 100.0)
            time.sleep(0.75)
            ui(root.destroy)

        except Exception as exc:
            result_code["code"] = 1
            set_status(f"Setup failed: {exc}", 0.0)
            ui(lambda: status_lbl.config(fg="#f87171"))

    threading.Thread(target=worker, daemon=True).start()
    root.mainloop()
    return result_code["code"]


def main() -> None:
    _ensure_streams()

    parser = argparse.ArgumentParser(
        description=f"{__app_name__} v{__version__} Standalone Installer & Runner"
    )
    parser.add_argument("--version", action="store_true", help="Print version and exit")
    parser.add_argument("--reinstall", action="store_true", help="Force re-installation")
    parser.add_argument("--uninstall", action="store_true", help="Uninstall AeroDrop cleanly")
    parser.add_argument("--install-to", type=str, default=None, help="Target install folder")
    parser.add_argument(
        "--silent-install",
        type=str,
        default=None,
        help="Non-interactive extraction to a folder (for automated testing)",
    )
    args, passthrough = parser.parse_known_args()

    if args.version:
        print(f"{__app_name__} {__version__}")
        return

    if args.uninstall:
        if PROGRAM_FILES_DIR.exists() and not is_admin() and os.name == "nt":
            if getattr(sys, "frozen", False):
                ctypes.windll.shell32.ShellExecuteW(
                    None, "runas", sys.executable, "--uninstall", None, 1
                )
                return
        perform_uninstall()
        return

    if args.silent_install:
        dest = Path(args.silent_install)
        extract_payload(payload_zip_path(), dest, lambda *_: None)
        print(f"SILENT_INSTALL_OK: {dest}")
        return

    # Fast Path: Already installed at current version -> launch immediately!
    if not args.reinstall and not args.install_to:
        existing = find_existing_install()
        if existing:
            launch_installed_app(existing, passthrough, de_elevate=False)
            return

    # First-Run / Upgrade Path: Prefer C:\Program Files\AeroDrop via one-time UAC
    if args.install_to:
        target = Path(args.install_to)
    else:
        target = PROGRAM_FILES_DIR
        if os.name == "nt" and not is_admin():
            if request_uac_elevation(PROGRAM_FILES_DIR):
                # Elevated single-window setup is now taking over
                return
            # User declined UAC -> graceful fallback to %LOCALAPPDATA%\AeroDrop
            target = LOCAL_APP_DIR

    code = run_single_window_installer(target, passthrough, auto_launch=True)
    sys.exit(code)


if __name__ == "__main__":
    main()
