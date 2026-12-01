"""Download synthetic (StyleGAN) faces: nobody in these pictures exists. Usage: fetch_faces.py OUT_DIR COUNT"""
import hashlib, sys, time, urllib.request
from pathlib import Path

out, count = Path(sys.argv[1]), int(sys.argv[2])
out.mkdir(parents=True, exist_ok=True)
seen = {p.stem for p in out.glob("*.jpg")}
fails = 0
while len(seen) < count and fails < 30:
    try:
        req = urllib.request.Request("https://thispersondoesnotexist.com/random-person.jpeg",
                                     headers={"User-Agent": "Mozilla/5.0"})
        data = urllib.request.urlopen(req, timeout=30).read()
        if data[:2] != b"\xff\xd8" or len(data) < 100_000:
            raise ValueError("not a jpeg")
        h = hashlib.md5(data).hexdigest()[:12]
        if h not in seen:
            (out / f"{h}.jpg").write_bytes(data)
            seen.add(h)
        fails = 0
    except Exception as e:
        fails += 1
        print("fail", e, flush=True)
        time.sleep(5)
    time.sleep(1.3)
print("done", len(seen), flush=True)
