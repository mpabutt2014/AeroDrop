"""Reproducible two-stage build pipeline for AeroDrop:

Stage 1: Build fast uncompressed AeroDropApp (--onedir) and zip into build/aerodrop_payload.zip
Stage 2: Build standalone single-window self-installing runner dist/AeroDrop.exe (--onefile)
Stage 3: Generate SHA256SUMS.txt and (optionally) local .nupkg bundle
"""

from __future__ import annotations

import argparse
import hashlib
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUILD = ROOT / "build"
DIST = ROOT / "dist"

HIDDEN_IMPORTS = [
    "uvicorn.logging",
    "uvicorn.loops",
    "uvicorn.loops.auto",
    "uvicorn.protocols",
    "uvicorn.protocols.http",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.websockets",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan",
    "uvicorn.lifespan.on",
    "pystray._win32",
]


def _run(cmd: list[str]) -> None:
    print(">", " ".join(cmd))
    subprocess.run(cmd, cwd=str(ROOT), check=True)


def zip_directory(src_dir: Path, out_zip: Path) -> None:
    out_zip.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for file_path in sorted(src_dir.rglob("*")):
            if file_path.is_file():
                zf.write(file_path, arcname=file_path.relative_to(src_dir).as_posix())
    print(f"Packed payload zip: {out_zip} ({out_zip.stat().st_size:,} bytes)")


def write_checksums(files: list[Path], out_file: Path) -> None:
    lines = []
    for f in files:
        if f.exists():
            digest = hashlib.sha256(f.read_bytes()).hexdigest()
            lines.append(f"{digest}  {f.name}")
    out_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Wrote checksums: {out_file}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Build AeroDrop standalone runner")
    parser.add_argument(
        "--with-local-nupkg",
        action="store_true",
        help="Also generate a local .nupkg using scripts/build_nupkg.py",
    )
    args = parser.parse_args()

    py = sys.executable

    # 1. Generate icons
    _run([py, "scripts/generate_icon.py"])

    # 2. Stage 1: Build core AeroDropApp (--onedir for instant startup once installed)
    stage1_cmd = [
        py, "-m", "PyInstaller",
        "--noconfirm", "--clean", "--onedir", "--noconsole",
        "--name", "AeroDropApp",
        "--icon", "assets/aerodrop.ico",
        "--add-data", "static;static",
        "--add-data", "assets/aerodrop.png;assets",
        "--add-data", "assets/aerodrop.ico;assets",
    ]
    for imp in HIDDEN_IMPORTS:
        stage1_cmd.extend(["--hidden-import", imp])
    stage1_cmd.append("app.py")
    _run(stage1_cmd)

    # 3. Compress AeroDropApp folder into build/aerodrop_payload.zip
    payload_zip = BUILD / "aerodrop_payload.zip"
    zip_directory(DIST / "AeroDropApp", payload_zip)

    # 4. Stage 2: Build standalone single-window self-installing runner dist/AeroDrop.exe
    stage2_cmd = [
        py, "-m", "PyInstaller",
        "--noconfirm", "--clean", "--onefile", "--noconsole",
        "--name", "AeroDrop",
        "--icon", "assets/aerodrop.ico",
        "--add-data", f"{payload_zip};.",
        "--add-data", "assets/aerodrop.ico;assets",
        "installer/bootstrapper.py",
    ]
    _run(stage2_cmd)

    exe_path = DIST / "AeroDrop.exe"
    print(f"Built standalone runner: {exe_path} ({exe_path.stat().st_size:,} bytes)")

    artifacts = [exe_path]
    if args.with_local_nupkg:
        _run([py, "scripts/build_nupkg.py"])
        for p in sorted(DIST.glob("AeroDrop.*.nupkg")):
            artifacts.append(p)

    write_checksums(artifacts, DIST / "SHA256SUMS.txt")


if __name__ == "__main__":
    main()
