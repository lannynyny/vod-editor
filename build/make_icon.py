#!/usr/bin/env python3
"""
make_icon.py — generate build/icon.ico for VOD Editor.

A simplified Magic: The Gathering card back: a dark beveled leather panel with a
gold rim, the five WUBRG mana circles arranged in a ring, and a play button in
the centre. PyInstaller embeds this into the exe (see vod_editor.spec), so the
Start-menu and desktop shortcuts pick it up automatically.

Run:  buildvenv\\Scripts\\python.exe build\\make_icon.py
Needs Pillow (build-time only).
"""

import math
import os

from PIL import Image, ImageDraw

SS = 1024                     # supersampled master; downscaled with LANCZOS at the end
OUT = os.path.join(os.path.dirname(__file__), "icon.ico")

# Theme (mirrors the app): deep leather + gold.
BG_OUTER = (13, 9, 0, 255)        # --bg  #0d0900
BG_INNER = (42, 28, 12, 255)      # warm leather centre
GOLD = (200, 168, 48, 255)        # --gold #c8a830
GOLD_DIM = (120, 96, 28, 255)

# WUBRG — vivid, readable on dark leather. Order clockwise from top.
WUBRG = [
    (244, 236, 203, 255),   # White
    (46, 139, 214, 255),    # Blue
    (38, 38, 40, 255),      # Black
    (210, 59, 46, 255),     # Red
    (58, 160, 90, 255),     # Green
]


def rounded_rect(draw, box, radius, **kw):
    draw.rounded_rectangle(box, radius=radius, **kw)


def build() -> Image.Image:
    img = Image.new("RGBA", (SS, SS), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    c = SS / 2

    # --- card-back panel: radial-ish leather via stacked rounded rects ---
    margin = SS * 0.06
    rad = SS * 0.20
    rounded_rect(d, (margin, margin, SS - margin, SS - margin), rad,
                 fill=BG_OUTER)
    # warm inner glow (concentric shrinking rects blended toward BG_INNER)
    steps = 26
    for i in range(steps):
        t = i / (steps - 1)
        inset = margin + (SS * 0.30) * t
        col = tuple(int(BG_OUTER[k] + (BG_INNER[k] - BG_OUTER[k]) * t) for k in range(4))
        rounded_rect(d, (inset, inset, SS - inset, SS - inset),
                     rad * (1 - 0.5 * t), fill=col)

    # --- gold beveled rim ---
    lw = max(2, int(SS * 0.018))
    rounded_rect(d, (margin, margin, SS - margin, SS - margin), rad,
                 outline=GOLD, width=lw)
    inner_m = margin + SS * 0.045
    rounded_rect(d, (inner_m, inner_m, SS - inner_m, SS - inner_m),
                 rad * 0.7, outline=GOLD_DIM, width=max(1, lw // 2))

    # --- five WUBRG circles in a ring ---
    ring_r = SS * 0.285
    dot_r = SS * 0.105
    for i, col in enumerate(WUBRG):
        ang = math.radians(-90 + i * 72)
        x = c + ring_r * math.cos(ang)
        y = c + ring_r * math.sin(ang)
        # subtle gold outline so the black circle stays visible on dark leather
        d.ellipse((x - dot_r, y - dot_r, x + dot_r, y + dot_r),
                  fill=col, outline=GOLD_DIM, width=max(1, int(SS * 0.006)))

    # --- centre play button ---
    disc_r = SS * 0.165
    d.ellipse((c - disc_r, c - disc_r, c + disc_r, c + disc_r),
              fill=(8, 5, 0, 255), outline=GOLD, width=max(2, int(SS * 0.013)))
    t = disc_r * 0.78
    tri = [
        (c - t * 0.45, c - t * 0.62),
        (c - t * 0.45, c + t * 0.62),
        (c + t * 0.72, c),
    ]
    d.polygon(tri, fill=GOLD)

    return img.resize((256, 256), Image.LANCZOS)


def main():
    master = build()
    master.save(OUT, sizes=[(16, 16), (24, 24), (32, 32), (48, 48),
                            (64, 64), (128, 128), (256, 256)])
    print(f"wrote {OUT}")


if __name__ == "__main__":
    main()
