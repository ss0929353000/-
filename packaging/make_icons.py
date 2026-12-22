"""Generate multi-resolution Windows (.ico) and macOS (.icns) icons matching web/static/logo.svg."""
from __future__ import annotations

import io
import struct
from pathlib import Path
from PIL import Image, ImageDraw, ImageFilter


def render_logo(size: int = 1024) -> Image.Image:
    s = size / 128.0
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))

    # Subtle outer halo
    halo = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    hd = ImageDraw.Draw(halo, "RGBA")
    hd.ellipse([6 * s, 6 * s, 122 * s, 122 * s], fill=(216, 179, 106, 55))
    halo = halo.filter(ImageFilter.GaussianBlur(radius=6 * s))
    img = Image.alpha_composite(img, halo)
    draw = ImageDraw.Draw(img, "RGBA")

    # Orbital arcs
    arc_box = [4 * s, 4 * s, 124 * s, 124 * s]
    draw.arc(arc_box, start=270, end=330, fill=(216, 179, 106, 240), width=max(2, round(2.4 * s)))
    draw.arc(arc_box, start=90, end=150, fill=(0, 229, 153, 210), width=max(2, round(2.4 * s)))

    # Chamfered Octagon Medallion
    oct_pts = [
        (44.1 * s, 16 * s), (83.9 * s, 16 * s),
        (112 * s, 44.1 * s), (112 * s, 83.9 * s),
        (83.9 * s, 112 * s), (44.1 * s, 112 * s),
        (16 * s, 83.9 * s), (16 * s, 44.1 * s),
    ]
    draw.polygon(oct_pts, fill=(10, 14, 22, 255))
    draw.line(oct_pts + [oct_pts[0]], fill=(230, 194, 118, 255), width=max(2, round(3.0 * s)), joint="curve")

    inner_pts = [
        (47.2 * s, 23.5 * s), (80.8 * s, 23.5 * s),
        (104.5 * s, 47.2 * s), (104.5 * s, 80.8 * s),
        (80.8 * s, 104.5 * s), (47.2 * s, 104.5 * s),
        (23.5 * s, 80.8 * s), (23.5 * s, 47.2 * s),
    ]
    draw.line(inner_pts + [inner_pts[0]], fill=(216, 179, 106, 85), width=max(1, round(1.2 * s)))

    # Center offset (64, 69.2)
    cx, cy = 64.0 * s, 69.2 * s

    # Baseline
    draw.line([cx - 26.8 * s, cy + 19.4 * s, cx + 26.8 * s, cy + 19.4 * s],
              fill=(255, 255, 255, 50), width=max(1, round(1.2 * s)))

    # Candle 1 (Silver)
    draw.line([cx - 15.7 * s, cy - 7.4 * s, cx - 15.7 * s, cy + 16.6 * s],
              fill=(199, 211, 228, 255), width=max(2, round(2.0 * s)))
    draw.rectangle([cx - 19.8 * s, cy - 0.9 * s, cx - 11.7 * s, cy + 11.1 * s],
                   fill=(178, 193, 214, 255))

    # Candle 2 (Brushed Gold)
    draw.line([cx, cy - 20.3 * s, cx, cy + 10.2 * s],
              fill=(242, 210, 139, 255), width=max(2, round(2.0 * s)))
    draw.rectangle([cx - 4.05 * s, cy - 12.9 * s, cx + 4.05 * s, cy + 3.7 * s],
                   fill=(232, 197, 118, 255))

    # Candle 3 (Emerald)
    draw.line([cx + 15.7 * s, cy - 28.6 * s, cx + 15.7 * s, cy + 1.8 * s],
              fill=(0, 229, 153, 255), width=max(2, round(2.0 * s)))
    draw.rectangle([cx + 11.65 * s, cy - 22.2 * s, cx + 19.75 * s, cy - 4.6 * s],
                   fill=(25, 224, 155, 255))

    # Alpha Evolution Curve + Diamond Apex with glow
    glow_layer = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow_layer, "RGBA")
    curve = [
        (cx - 24.9 * s, cy + 15.7 * s),
        (cx - 7.4 * s, cy + 8.3 * s),
        (cx + 8.3 * s, cy - 5.5 * s),
        (cx + 24.9 * s, cy - 25.8 * s),
    ]
    diamond = [
        (cx + 24.9 * s, cy - 30.8 * s),
        (cx + 29.9 * s, cy - 25.8 * s),
        (cx + 24.9 * s, cy - 20.8 * s),
        (cx + 19.9 * s, cy - 25.8 * s),
    ]
    gd.line(curve, fill=(255, 255, 255, 220), width=max(3, round(3.4 * s)), joint="curve")
    gd.polygon(diamond, fill=(255, 255, 255, 220))
    glow_blur = glow_layer.filter(ImageFilter.GaussianBlur(radius=2.5 * s))
    img = Image.alpha_composite(img, glow_blur)

    draw = ImageDraw.Draw(img, "RGBA")
    draw.line(curve, fill=(255, 255, 255, 255), width=max(2, round(2.8 * s)), joint="curve")
    draw.polygon(diamond, fill=(255, 255, 255, 255))

    return img


def save_icns(base_img: Image.Image, out_path: Path) -> None:
    """Write a standard Apple ICNS container using PNG-encoded icon chunks."""
    # Standard modern macOS PNG icon types
    chunk_specs = [
        (b"icp4", 16),
        (b"icp5", 32),
        (b"icp6", 64),
        (b"ic07", 128),
        (b"ic08", 256),
        (b"ic09", 512),
        (b"ic10", 1024),
        (b"ic11", 32),   # 16x16@2x
        (b"ic12", 64),   # 32x32@2x
        (b"ic13", 256),  # 128x128@2x
        (b"ic14", 512),  # 256x256@2x
    ]
    png_cache: dict[int, bytes] = {}
    chunks: list[bytes] = []
    for tag, px in chunk_specs:
        if px not in png_cache:
            resized = base_img.resize((px, px), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            resized.save(buf, format="PNG")
            png_cache[px] = buf.getvalue()
        payload = png_cache[px]
        chunks.append(tag + struct.pack(">I", len(payload) + 8) + payload)

    body = b"".join(chunks)
    header = b"icns" + struct.pack(">I", len(body) + 8)
    out_path.write_bytes(header + body)


if __name__ == "__main__":
    here = Path(__file__).resolve().parent
    base = render_logo(1024)

    ico_path = here / "app_icon.ico"
    base.save(ico_path, format="ICO", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    print(f"Saved Windows icon: {ico_path} ({ico_path.stat().st_size} bytes)")

    icns_path = here / "app_icon.icns"
    save_icns(base, icns_path)
    print(f"Saved macOS icon  : {icns_path} ({icns_path.stat().st_size} bytes)")
