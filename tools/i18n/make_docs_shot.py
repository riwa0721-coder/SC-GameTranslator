# -*- coding: utf-8 -*-
"""把几种语言的界面截图拼成一张图，放到 docs/i18n/languages.png 供 README 用。"""
import io
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(BASE, "libs"))
from PIL import Image, ImageDraw  # noqa: E402

SRC = os.path.join(BASE, "appdata", "i18n-audit")
OUT_DIR = os.path.join(BASE, "docs", "i18n")
os.makedirs(OUT_DIR, exist_ok=True)

PICKS = [
    ("English", "en-main.png"),
    ("Deutsch", "de-main.png"),
    ("日本語", "ja-main.png"),
    ("العربية", "ar-main.png"),
]
scale = 0.56
pad = 10
label_h = 26
tiles = []
for name, fn in PICKS:
    path = os.path.join(SRC, fn)
    if not os.path.isfile(path):
        print("missing", path)
        continue
    img = Image.open(path).convert("RGB")
    w = int(img.width * scale)
    h = int(img.height * scale)
    tiles.append((name, img.resize((w, h), Image.LANCZOS)))

if not tiles:
    sys.exit("no screenshots")
tw, th = tiles[0][1].size
cols, rows = 2, 2
canvas = Image.new("RGB", (cols * tw + (cols + 1) * pad,
                           rows * (th + label_h) + (rows + 1) * pad),
                   (240, 241, 245))
draw = ImageDraw.Draw(canvas)
for i, (name, img) in enumerate(tiles):
    cx = pad + (i % cols) * (tw + pad)
    cy = pad + (i // cols) * (th + label_h + pad)
    draw.rectangle([cx - 2, cy - 2, cx + tw + 2, cy + th + 2], fill=(255, 255, 255))
    canvas.paste(img, (cx, cy))
    draw.text((cx + 4, cy + th + 4), name, fill=(60, 64, 72))
out = os.path.join(OUT_DIR, "languages.png")
canvas.save(out, "PNG", optimize=True)
print("saved", out, canvas.size)
