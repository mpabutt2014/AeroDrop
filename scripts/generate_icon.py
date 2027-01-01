"""Generate crisp AeroDrop PNG and multi-resolution Windows ICO icons using Pillow."""

from __future__ import annotations

import math
from pathlib import Path
from PIL import Image, ImageDraw


def build_icons(out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    size = 512
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Rounded gradient squircle background
    radius = 112
    bg = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    px = bg.load()
    for y in range(size):
        for x in range(size):
            t = (x * 0.55 + y * 0.45) / size
            r = int(14 + (99 - 14) * t)
            g = int(165 + (102 - 165) * t)
            b = int(233 + (241 - 233) * t)
            px[x, y] = (r, g, b, 255)

    mask = Image.new("L", (size, size), 0)
    mdraw = ImageDraw.Draw(mask)
    mdraw.rounded_rectangle((20, 20, size - 20, size - 20), radius=radius, fill=255)
    img.paste(bg, (0, 0), mask)
    draw = ImageDraw.Draw(img)

    cx, cy = size // 2, size // 2 + 12

    # Concentric wireless arcs (AirDrop / AeroDrop motif)
    for r, width, alpha in ((150, 22, 255), (102, 22, 235), (54, 22, 220)):
        bbox = (cx - r, cy - r, cx + r, cy + r)
        draw.arc(bbox, start=145, end=395, fill=(255, 255, 255, alpha), width=width)

    # Center transmitter dot
    dot_r = 22
    draw.ellipse((cx - dot_r, cy - dot_r, cx + dot_r, cy + dot_r), fill=(255, 255, 255, 255))

    # Subtle upward drop arrow at bottom gap
    arrow_y = cy + 92
    draw.polygon(
        [(cx, cy + 44), (cx - 34, arrow_y), (cx + 34, arrow_y)],
        fill=(255, 255, 255, 235),
    )

    png_path = out_dir / "aerodrop.png"
    ico_path = out_dir / "aerodrop.ico"

    img.resize((256, 256), Image.Resampling.LANCZOS).save(png_path, format="PNG")
    img.save(
        ico_path,
        format="ICO",
        sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
    )
    print(f"Generated {png_path} and {ico_path}")


if __name__ == "__main__":
    build_icons(Path(__file__).resolve().parent.parent / "assets")
