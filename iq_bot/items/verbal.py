"""Verbal block (Gc): synonyms, analogies and odd-one-out, 5 options as buttons."""

import random

from PIL import Image, ImageDraw

import render as R
from items.verbal_bank import ANA, ODD, SYN

A_PARAM = 1.3
C_PARAM = 0.2
TIME_LIMIT = 45
LEVEL_B = {1: -2.4, 2: -1.6, 3: -0.8, 4: 0.0, 5: 0.8, 6: 1.6, 7: 2.4}

BANK = {}
for i, (word, opts, lvl) in enumerate(SYN, 1):
    BANK[f"s{i:03d}"] = {"type": "syn", "stem": word, "options": opts, "answer": 0, "level": lvl}
for i, (abc, opts, lvl) in enumerate(ANA, 1):
    BANK[f"a{i:03d}"] = {"type": "ana", "stem": list(abc), "options": opts, "answer": 0, "level": lvl}
for i, (words, odd, lvl) in enumerate(ODD, 1):
    BANK[f"o{i:03d}"] = {"type": "odd", "stem": None, "options": words, "answer": odd, "level": lvl}

TYPE_WEIGHT = {"syn": 0.55, "ana": 0.3, "odd": 0.15}
PRACTICE = {"type": "ana", "stem": ["день", "светло", "ночь"], "options": ["темно", "звёзды", "сон", "луна", "холодно"],
            "answer": 0, "level": 0}


def _make(item_id: str, src: dict, rng: random.Random) -> dict:
    order = list(range(5))
    rng.shuffle(order)
    options = [src["options"][k] for k in order]
    correct = order.index(src["answer"])
    b = LEVEL_B.get(src["level"], -3.0)
    return {"id": item_id, "key": item_id, "type": src["type"], "stem": src["stem"], "options": options,
            "correct": correct, "a": A_PARAM, "b": b, "c": C_PARAM}


def generate(rng: random.Random, target_b: float, avoid: set | None = None, last_type: str | None = None) -> dict:
    avoid = avoid or set()
    pool = [(k, v) for k, v in BANK.items() if k not in avoid] or list(BANK.items())

    def score(kv):
        k, v = kv
        dist = abs(LEVEL_B[v["level"]] - target_b)
        weight = TYPE_WEIGHT[v["type"]] * (0.5 if v["type"] == last_type else 1.0)
        return dist - 0.6 * weight + rng.random() * 0.5

    item_id, src = min(pool, key=score)
    return _make(item_id, src, rng)


def practice(rng: random.Random) -> dict:
    return _make("practice", PRACTICE, rng)


def explain(item: dict) -> str:
    ans = item["options"][item["correct"]]
    if item["type"] == "ana":
        a, b, c = item["stem"]
        return f"{a.capitalize()} → {b}, как {c} → {ans}."
    if item["type"] == "odd":
        return f"Лишнее — «{ans}»."
    return f"«{item['stem'].capitalize()}» — это «{ans}»."


# ---------- rendering ----------

LABELS = {"syn": "Что ближе всего по смыслу?", "ana": "Продолжите по аналогии", "odd": "Какое слово лишнее?"}


def render(item: dict, reveal: bool = False) -> bytes:
    W, H = 1080, 560
    S = R.SS
    img = Image.new("RGB", (W * S, H * S), R.BG)
    d = ImageDraw.Draw(img)
    R.draw_centered(d, W * S / 2, 92 * S, LABELS[item["type"]], R.font(34 * S, "medium"), fill=R.MUTED)
    answer = item["options"][item["correct"]]
    if item["type"] == "syn":
        word = item["stem"].upper()
        f = R.fit_font(d, word, (W - 120) * S, 88 * S, "bold", min_size=40 * S)
        R.draw_centered(d, W * S / 2, 300 * S, word, f, fill=R.INK)
        if reveal:
            R.draw_centered(d, W * S / 2, 420 * S, answer, R.font(46 * S, "semibold"), fill=R.GOOD)
    elif item["type"] == "ana":
        a, b, c = (w.upper() for w in item["stem"])
        right = answer.upper() if reveal else "?"
        size = 58
        while True:
            f = R.font(size * S, "bold")
            lw = max(R.text_size(d, t, f)[0] for t in (a, c))
            rw = max(R.text_size(d, t, f)[0] for t in (b, right))
            mid = 110 * S
            if lw + mid + rw <= (W - 90) * S or size <= 30:
                break
            size -= 2
        x0 = (W * S - (lw + mid + rw)) / 2
        arrow_f = R.font(int(size * 0.9) * S, "regular")
        for y, left, rt, color in ((235, a, b, R.INK), (365, c, right, R.GOOD if reveal else R.ACCENT)):
            w_l, _ = R.text_size(d, left, f)
            R.draw_centered(d, x0 + lw - w_l / 2, y * S, left, f, fill=R.INK)
            R.draw_centered(d, x0 + lw + mid / 2, y * S, "→", arrow_f, fill=R.MUTED)
            w_r, _ = R.text_size(d, rt, f)
            R.draw_centered(d, x0 + lw + mid + w_r / 2, y * S, rt, f, fill=color)
    else:
        words = item["options"]
        f = R.font(44 * S, "semibold")
        rows = [words[:3], words[3:]]
        for ri, row in enumerate(rows):
            widths = [R.text_size(d, w, f)[0] + 64 * S for w in row]
            gap = 22 * S
            total = sum(widths) + gap * (len(row) - 1)
            x = (W * S - total) / 2
            y = (215 + ri * 125) * S
            for w, wd in zip(row, widths):
                hit = reveal and w == answer
                d.rounded_rectangle([x, y, x + wd, y + 92 * S], radius=46 * S,
                                    fill="#EBFBEE" if hit else R.CARD, outline=R.GOOD if hit else R.BORDER,
                                    width=3 * S)
                R.draw_centered(d, x + wd / 2, y + 46 * S, w, f, fill=R.GOOD if hit else R.INK)
                x += wd + gap
    return R.png(img.resize((W, H), Image.LANCZOS))
