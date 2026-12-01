"""The picture for "which of the four is …?": a 2×2 grid of faces with numbers."""

import io
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

CELL = 420
GAP = 8
FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"


def collage(paths: list[Path]) -> bytes:
    side = CELL * 2 + GAP
    img = Image.new("RGB", (side, side), "white")
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype(FONT, 44)
    except OSError:
        font = ImageFont.load_default()
    for k, path in enumerate(paths):
        x, y = (k % 2) * (CELL + GAP), (k // 2) * (CELL + GAP)
        with Image.open(path) as face:
            img.paste(face.convert("RGB").resize((CELL, CELL), Image.LANCZOS), (x, y))
        r = 34
        cx, cy = x + r + 12, y + r + 12
        draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill="white", outline=(40, 40, 40), width=3)
        draw.text((cx, cy), str(k + 1), font=font, fill=(20, 20, 20), anchor="mm")
    out = io.BytesIO()
    img.save(out, "JPEG", quality=86)
    return out.getvalue()
