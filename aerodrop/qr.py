"""Responsive, uncropped SVG QR code generator using segno."""

from __future__ import annotations

import io
import segno


def make_qr_svg(data: str, dark: str = "#0f172a", light: str = "#ffffff") -> str:
    """Return a responsive inline SVG with viewBox and generous quiet zone (never cropped)."""
    qr = segno.make(data, error="m")
    buf = io.BytesIO()
    qr.save(
        buf,
        kind="svg",
        scale=1,
        border=3,
        omitsize=True,
        dark=dark,
        light=light,
        xmldecl=False,
        svgclass="aerodrop-qr",
    )
    return buf.getvalue().decode("utf-8")
