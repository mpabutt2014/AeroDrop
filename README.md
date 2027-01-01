# AeroDrop v3.0 — Modern, Hardened Local & Offline Direct AirDrop for Windows

A fast, zero-cloud, local Wi-Fi **and 100% Offline Direct Mode** file, folder, screenshot & clipboard sharing desktop app for **Windows PC ↔ iPhone, Android, Mac, and other Windows PCs** — packaged as a **single standalone `AeroDrop.exe`** with zero extra files required.

## Highlights
- **NEW in v3.0 — Resumable Multi-GB Chunked Transfers & 3× Parallel Photo Uploads:** Large videos (`> 6 MB`) upload in resumable 2 MB chunks with automatic `HEAD` offset recovery if Wi-Fi drops, while multi-photo camera rolls stream across 3 parallel workers!
- **NEW in v3.0 — Recursive Folder Transfers:** Drag & drop entire folders, click **Share Folder**, or right-click any folder in Windows Explorer → **"Send Folder with AeroDrop"** (preserves nested directories PC ↔ PC or packs a streaming `.zip` for phones).
- **NEW in v3.0 — Universal Clipboard & Screenshot Beam:** Copy text or snap a screenshot (`Win+Shift+S`) and beam it to your paired phone in 1 click (or enable auto-sync for copied text).
- **NEW in v3.0 — Trusted Devices & 1-Click Verified Auto-Updater:** Remember phones for 30 days (no QR rescan after restart), click **Accept & Trust** for known PCs, preview received photos with inline thumbnails, and update AeroDrop via GitHub Releases with SHA-256 verification.
- **Direct Mode (Zero Wi-Fi Router / 100% Offline):** Creates a private Wi-Fi Direct SoftAP directly on your Windows laptop with zero router and zero internet. Point your iPhone/Android camera at the Wi-Fi Join QR (1 tap to join) → auto-pair & beam files at full Wi-Fi speed (30–60 MB/s) with zero phone apps!
- **Single-File Self-Installing Runner (`AeroDrop.exe`):** First run opens one modern setup window, extracts once to `C:\Program Files\AeroDrop`, configures Firewall + Desktop/Start Menu shortcuts + Explorer file & folder right-click menus, and launches de-elevated. Every run after launches in `<1s` with zero UAC prompts.
- **Windows System Tray & Single-Instance Mode:** Optionally stays quietly ready in your Windows System Tray when you close the window; relaunching focuses the running app cleanly.
- **Hardened Security (Zero Phone Cert Warnings):**
  - **HttpOnly SameSite Cookies + 256-bit Tokens:** Zero session tokens leaked in download URLs or Safari history.
  - **Brute-Force PIN Lockout & Peer Rate Limiting:** 5-attempt PIN lockout (`429`), AirDrop-style Receiving Modes (`Everyone / Paired Only / Off`), per-device revocation, and IP blocking.
  - **True End-to-End SHA-256 Verification:** Client-side SHA-256 verified on receipt (works over HTTP without `crypto.subtle`), plus streaming disk-backed `.zip` downloads (zero RAM bloat) and full Unicode/emoji filename support.

---

## Install & Run

### Option 1: Direct Standalone Runner `AeroDrop.exe` (Zero Extra Files)
1. Download **`AeroDrop.exe`** from [GitHub Releases](https://github.com/mpabutt2014/AeroDrop/releases).
2. Double-click **`AeroDrop.exe`**:
   - **First run:** Opens a single modern setup window, extracts AeroDrop once into `C:\Program Files\AeroDrop` (or `%LOCALAPPDATA%\AeroDrop` if UAC is declined), checks/installs browser runtime extensions if missing, configures Private Wi-Fi Windows Firewall rules + Desktop/Start Menu shortcuts, and launches AeroDrop automatically.
   - **Every run after that:** Launches instantly with zero UAC prompts and zero re-extraction.
   - Uninstall anytime via **Windows Settings → Installed Apps → AeroDrop** (or `AeroDrop.exe --uninstall`).

### Option 2: Install via NuGet / .NET Global Tool
Once published to NuGet.org (or GitHub Packages):
```powershell
dotnet tool install -g AeroDrop
aerodrop
```
Or install from GitHub Packages:
```powershell
dotnet tool install -g AeroDrop --add-source https://nuget.pkg.github.com/mpabutt2014/index.json
aerodrop
```

---

## Build From Source
```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt pyinstaller pillow
.\.venv\Scripts\python.exe scripts\generate_icon.py
.\.venv\Scripts\python.exe -m PyInstaller --noconfirm --clean --onefile --noconsole --name AeroDrop --icon assets/aerodrop.ico --add-data "static;static" app.py
.\.venv\Scripts\python.exe scripts\build_nupkg.py
```

## Publishing to NuGet.org via GitHub Actions
Push a version tag (e.g. `v1.0.0`) or run the **Build & Publish AeroDrop** workflow manually:
- Always publishes the `.nupkg` to **GitHub Packages** automatically.
- Automatically publishes to **NuGet.org** once you add your `NUGET_API_KEY` under **Repo Settings → Secrets and variables → Actions**.
