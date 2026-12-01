"""Turn the labelled downloads into the game's face set. Usage: build_faces.py RAW_DIR SHEETS_DIR FACES_DIR

labels.txt in SHEETS_DIR: "<number on the sheet> m|f|x" (x = a child, a broken picture, unclear: left out)."""
import json, sys
from pathlib import Path
from PIL import Image

raw, sheets, out = (Path(a) for a in sys.argv[1:4])
out.mkdir(parents=True, exist_ok=True)
order = (sheets / "order.txt").read_text().split()
faces = {}
for line in (sheets / "labels.txt").read_text().splitlines():
    k, sex = line.split()
    if sex not in "mf":
        continue
    stem = order[int(k)]
    target = out / f"{stem}.jpg"
    if not target.exists():
        with Image.open(raw / f"{stem}.jpg") as img:
            img.convert("RGB").resize((640, 640), Image.LANCZOS).save(target, "JPEG", quality=88)
    faces[stem] = sex
for p in out.glob("*.jpg"):
    if p.stem not in faces:
        p.unlink()
(out / "faces.json").write_text(json.dumps(faces, indent=0, sort_keys=True))
print(len(faces), "faces:", sum(v == "m" for v in faces.values()), "m,", sum(v == "f" for v in faces.values()), "f")
