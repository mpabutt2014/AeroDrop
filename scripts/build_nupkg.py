"""Build a spec-compliant NuGet (.nupkg) bundle containing the standalone AeroDrop.exe."""

from __future__ import annotations

import datetime
import hashlib
import uuid
import zipfile
from pathlib import Path

from aerodrop import __app_name__, __version__

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"


def build_nupkg(
    exe_path: Path,
    version: str = __version__,
    repo_url: str = "https://github.com/mpabutt2014/AeroDrop",
    author: str = "mpabutt2014",
) -> Path:
    if not exe_path.exists():
        raise FileNotFoundError(f"Standalone exe not found: {exe_path}")

    pkg_id = __app_name__
    out_nupkg = DIST / f"{pkg_id}.{version}.nupkg"
    psmdcp_name = uuid.uuid4().hex
    now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    nuspec_xml = f"""<?xml version="1.0" encoding="utf-8"?>
<package xmlns="http://schemas.microsoft.com/packaging/2013/05/nuspec.xsd">
  <metadata>
    <id>{pkg_id}</id>
    <version>{version}</version>
    <title>AeroDrop — Local AirDrop for Windows</title>
    <authors>{author}</authors>
    <owners>{author}</owners>
    <requireLicenseAcceptance>false</requireLicenseAcceptance>
    <license type="expression">MIT</license>
    <projectUrl>{repo_url}</projectUrl>
    <repository type="git" url="{repo_url}.git" />
    <icon>icon.png</icon>
    <readme>README.md</readme>
    <description>Modern, hardened AirDrop-style local Wi-Fi file and text sharing for Windows PC, iPhone, Android, and Mac. Bundled as a single standalone AeroDrop.exe with zero external runtime dependencies, ephemeral 256-bit session tokens, PIN brute-force lockout, and SHA-256 verification.</description>
    <tags>airdrop windows file-sharing local-network lan wifi qr transfer desktop exe</tags>
  </metadata>
</package>
"""

    content_types_xml = """<?xml version="1.0" encoding="utf-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml" />
  <Default Extension="psmdcp" ContentType="application/vnd.openxmlformats-package.core-properties+xml" />
  <Default Extension="nuspec" ContentType="application/octet" />
  <Default Extension="exe" ContentType="application/octet" />
  <Default Extension="md" ContentType="application/octet" />
  <Default Extension="png" ContentType="application/octet" />
</Types>
"""

    rels_xml = f"""<?xml version="1.0" encoding="utf-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Type="http://schemas.microsoft.com/packaging/2010/07/manifest" Target="/{pkg_id}.nuspec" Id="R1" />
  <Relationship Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="/package/services/metadata/core-properties/{psmdcp_name}.psmdcp" Id="R2" />
</Relationships>
"""

    core_props_xml = f"""<?xml version="1.0" encoding="utf-8"?>
<coreProperties xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/" xmlns="http://schemas.openxmlformats.org/package/2006/metadata/core-properties">
  <dc:creator>{author}</dc:creator>
  <dc:description>Modern, hardened local AirDrop-style file sharing for Windows (standalone AeroDrop.exe bundle).</dc:description>
  <dc:identifier>{pkg_id}</dc:identifier>
  <version>{version}</version>
  <keywords>airdrop windows file-sharing lan wifi qr</keywords>
  <lastModifiedBy>AeroDrop Packager</lastModifiedBy>
  <dcterms:created>{now_iso}</dcterms:created>
</coreProperties>
"""

    readme_path = ROOT / "README.md"
    icon_path = ROOT / "assets" / "aerodrop.png"

    with zipfile.ZipFile(out_nupkg, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types_xml)
        zf.writestr("_rels/.rels", rels_xml)
        zf.writestr(f"{pkg_id}.nuspec", nuspec_xml)
        zf.writestr(
            f"package/services/metadata/core-properties/{psmdcp_name}.psmdcp",
            core_props_xml,
        )
        zf.write(exe_path, arcname="tools/AeroDrop.exe")
        if readme_path.exists():
            zf.write(readme_path, arcname="README.md")
        if icon_path.exists():
            zf.write(icon_path, arcname="icon.png")

    sha = hashlib.sha256(out_nupkg.read_bytes()).hexdigest()
    print(f"Created NuGet package: {out_nupkg} ({out_nupkg.stat().st_size:,} bytes)")
    print(f"SHA-256: {sha}")
    return out_nupkg


if __name__ == "__main__":
    build_nupkg(DIST / "AeroDrop.exe")
