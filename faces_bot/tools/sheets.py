"""Contact sheets of the downloaded faces, for labelling by eye. Usage: sheets.py RAW_DIR OUT_DIR"""
import sys
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

raw, out = Path(sys.argv[1]), Path(sys.argv[2])
out.mkdir(parents=True, exist_ok=True)
order_file = out / "order.txt"
order = order_file.read_text().split() if order_file.exists() else []
new = sorted((p for p in raw.glob("*.jpg") if p.stem not in set(order)), key=lambda p: p.stat().st_mtime)
order += [p.stem for p in new]
order_file.write_text("\n".join(order))
COLS, ROWS, CELL = 5, 5, 240
font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 26)
per = COLS * ROWS
for s in range(0, len(order), per):
    path = out / f"sheet_{s // per:02d}.jpg"
    chunk = order[s:s + per]
    if path.exists() and len(chunk) == per:
        continue
    if len(chunk) < per and "--all" not in sys.argv:
        continue
    img = Image.new("RGB", (COLS * CELL, ROWS * CELL), "white")
    d = ImageDraw.Draw(img)
    for k, stem in enumerate(chunk):
        x, y = (k % COLS) * CELL, (k // COLS) * CELL
        with Image.open(raw / f"{stem}.jpg") as f:
            img.paste(f.convert("RGB").resize((CELL, CELL), Image.LANCZOS), (x, y))
        d.rectangle((x, y, x + 62, y + 32), fill="black")
        d.text((x + 4, y + 2), str(s + k), font=font, fill="yellow")
    img.save(path, quality=80)
    print(path)
