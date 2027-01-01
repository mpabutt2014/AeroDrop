# AeroDrop — Modern, Hardened AirDrop for Windows

A fast, zero-cloud, local Wi-Fi file and clipboard sharing desktop app for **Windows PC ↔ iPhone, Android, Mac, and other Windows PCs** — packaged as a **single standalone `AeroDrop.exe`** with zero extra files required.

## Highlights
- **Single-File Standalone `.exe`:** Double-click `AeroDrop.exe` and go—no Python, no installer clutter, no extra DLLs.
- **Zero-Install Mobile Companion:** Scan the crisp QR code with your iPhone or Android camera to send photos, videos, documents, and text over local Wi-Fi at full LAN speed, or download files shared from your PC (single file or **Download All `.zip`**).
- **Windows PC ↔ Windows PC Auto-Discovery:** Nearby AeroDrop PCs automatically appear on the animated radar via UDP broadcast + multicast, with AirDrop-style **Accept / Decline** modals and live transfer progress.
- **Hardened Local Security (Zero Phone Cert Warnings):**
  - **256-bit Ephemeral Session Tokens:** The 6-digit one-time PIN is exchanged once for a sliding 4-hour bearer token.
  - **Brute-Force PIN Lockout:** 5 failed attempts automatically lock out the offending IP (`429 Too Many Requests`).
  - **Per-Device Instant Revocation:** Kick/revoke any paired phone in one click, or regenerate the PIN to invalidate all active sessions.
  - **SHA-256 Integrity Verification:** Every file transfer computes and verifies SHA-256 hashes (mismatch rejected automatically on PC-to-PC transfers).
  - **Built-in One-Click Firewall Setup:** Configure Private-network Windows Firewall rules straight from the app UI.
- **Modern Adaptive UI:** Dark and Light themes, zero-copy native file picker for multi-GB videos, drag-and-drop directly onto device bubbles, and instant two-way Text/Link drops.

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
