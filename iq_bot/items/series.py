"""Number series (quantitative and inductive reasoning, Gq/Gf). The answer is typed: no guessing.

Item families follow the generative components of Arendasy & Sommer and the number-series generator of
Sun, Liu & Luo (2019, Frontiers in Psychology 10:884): rule type, number of rules, two-step rules
(a rule on the differences), periodicity and size of numbers predict difficulty (77 % of variance; two-step
items about 2 logits harder than one-step). Family difficulties below are on the young-adult reference scale.

Quality control: an independent solver tries simple rule families (polynomials up to 3rd order, geometric,
linear recurrences of order 1–2, alternating and interleaved rules, two-step rules on the differences);
an item is rejected if any of them fits all shown terms but predicts a different next number.
"""

import itertools
import random
from fractions import Fraction

from PIL import Image, ImageDraw

import render as R

A_PARAM = 1.6
C_PARAM = 0.0
TIME_LIMIT = 90
MAX_VALUE = 2000


def _arith(rng):
    a, d = rng.randint(1, 30), rng.randint(2, 9)
    t = [a + i * d for i in range(7)]
    return t[:6], t[6], f"каждое следующее число больше на {d}"


def _arith_dec(rng):
    d = rng.randint(3, 9)
    a = rng.randint(6 * d + 2, 99)
    t = [a - i * d for i in range(7)]
    return t[:6], t[6], f"каждое следующее число меньше на {d}"


def _geom(rng):
    r = rng.choice([2, 2, 3])
    a = rng.randint(1, 5) if r == 2 else rng.randint(1, 2)
    t = [a * r ** i for i in range(7)]
    return t[:6], t[6], f"каждое следующее число в {r} раза больше"


def _arith2(rng):
    a, d, e = rng.randint(1, 20), rng.randint(1, 6), rng.randint(1, 3)
    t = [a]
    for i in range(6):
        t.append(t[-1] + d + i * e)
    return t[:6], t[6], f"разность между соседними числами каждый раз растёт на {e}"


def _alt2(rng):
    p, q = rng.sample(range(1, 10), 2)
    a = rng.randint(1, 20)
    t = [a]
    for i in range(6):
        t.append(t[-1] + (p if i % 2 == 0 else q))
    return t[:6], t[6], f"по очереди прибавляется {p} и {q}"


def _alt2_pm(rng):
    q = rng.randint(1, 6)
    p = rng.randint(q + 2, q + 8)
    a = rng.randint(5, 30)
    t = [a]
    for i in range(6):
        t.append(t[-1] + (p if i % 2 == 0 else -q))
    return t[:6], t[6], f"по очереди +{p} и −{q}"


def _interleave(rng):
    a, b = rng.randint(1, 20), rng.randint(20, 60)
    p = rng.randint(2, 7)
    q = rng.choice([-1, 1]) * rng.randint(2, 7)
    if b + 4 * q < 0:
        q = -q
    t = []
    for i in range(4):
        t += [a + i * p, b + i * q]
    sign = f"+{q}" if q > 0 else f"−{-q}"
    return t[:7], t[7], f"два ряда через одно: в одном +{p}, в другом {sign}"


def _fib(rng):
    x0, x1 = rng.randint(1, 6), rng.randint(1, 8)
    t = [x0, x1]
    while len(t) < 7:
        t.append(t[-1] + t[-2])
    return t[:6], t[6], "каждое число — сумма двух предыдущих"


def _squares(rng):
    s = rng.randint(1, 6)
    t = [(s + i) ** 2 for i in range(7)]
    return t[:6], t[6], f"квадраты чисел {s}, {s + 1}, {s + 2}…"


def _linrec(rng):
    k = rng.choice([2, 2, 3])
    m = rng.choice([-2, -1, 1, 2, 3]) if k == 2 else rng.choice([-1, 1])
    x = rng.randint(2, 5) if k == 2 else rng.randint(1, 3)
    t = [x]
    while len(t) < 7:
        t.append(t[-1] * k + m)
    sign = f"+ {m}" if m > 0 else f"− {-m}"
    return t[:6], t[6], f"каждое число = предыдущее × {k} {sign}"


def _diffgeom(rng):
    r = rng.choice([2, 2, 3])
    d, a = rng.randint(1, 3), rng.randint(1, 20)
    t = [a]
    for i in range(6):
        t.append(t[-1] + d * r ** i)
    return t[:6], t[6], f"разности между соседними числами каждый раз в {r} раза больше"


def _altops(rng):
    p, q = rng.choice([2, 3]), rng.randint(1, 6)
    x = rng.randint(1, 4)
    t = [x]
    for i in range(6):
        t.append(t[-1] * p if i % 2 == 0 else t[-1] + q)
    return t[:6], t[6], f"по очереди × {p} и + {q}"


def _multinc(rng):
    x, m0 = rng.randint(1, 3), rng.choice([1, 2])
    t = [x]
    for i in range(6):
        t.append(t[-1] * (m0 + i))
    return t[:6], t[6], f"множитель каждый раз растёт: × {m0}, × {m0 + 1}, × {m0 + 2}…"


def _cubes(rng):
    s = rng.randint(1, 3)
    t = [(s + i) ** 3 for i in range(7)]
    return t[:5], t[5], f"кубы чисел {s}, {s + 1}, {s + 2}…"


def _interleave_mixed(rng):
    a, b, p = rng.randint(1, 3), rng.randint(10, 40), rng.randint(2, 6)
    q = rng.choice([-1, 1]) * p
    t = []
    for i in range(4):
        t += [a * 2 ** i, b + i * q]
    sign = f"+{q}" if q > 0 else f"−{-q}"
    return t[:7], t[7], f"два ряда через одно: в одном × 2, в другом {sign}"


def _arith3(rng):
    a, d, s, f = rng.randint(1, 10), rng.randint(1, 4), rng.randint(1, 3), rng.randint(1, 2)
    t = [a]
    for i in range(6):
        t.append(t[-1] + d)
        d += s
        s += f
    return t[:6], t[6], f"разности растут, и прибавка к ним каждый раз больше на {f}"


def _trib(rng):
    start = rng.choice([(1, 1, 2), (0, 1, 1), (1, 2, 3), (2, 1, 3), (1, 1, 1), (1, 2, 2)])
    t = list(start)
    while len(t) < 8:
        t.append(t[-1] + t[-2] + t[-3])
    return t[:7], t[7], "каждое число — сумма трёх предыдущих"


def _rec2(rng):
    x0, x1 = rng.randint(1, 4), rng.randint(1, 5)
    t = [x0, x1]
    while len(t) < 7:
        t.append(t[-1] + 2 * t[-2])
    return t[:6], t[6], "каждое число = предыдущее + удвоенное позапрошлое"


def _period3(rng):
    p, q = rng.randint(2, 6), rng.randint(1, 5)
    x = rng.randint(1, 6)
    ops = [lambda v: v + p, lambda v: v * 2, lambda v: v - q]
    t = [x]
    for i in range(7):
        t.append(ops[i % 3](t[-1]))
    return t[:7], t[7], f"по кругу: + {p}, × 2, − {q}"


def _lin_n(rng):
    x = rng.randint(3, 6)
    sgn = rng.choice([1, -1])
    t = [x]
    for i in range(1, 7):
        t.append(2 * t[-1] + sgn * i)
    word = "прибавляется" if sgn > 0 else "вычитается"
    return t[:6], t[6], f"предыдущее × 2, и {word} 1, 2, 3…"


def _diff_fib(rng):
    a = rng.randint(1, 20)
    d = [1, 1] if rng.random() < 0.5 else [1, 2]
    while len(d) < 6:
        d.append(d[-1] + d[-2])
    t = [a]
    for x in d:
        t.append(t[-1] + x)
    return t[:6], t[6], "разности между соседними числами: каждая — сумма двух предыдущих разностей"


def _prod_prev(rng):
    start = rng.choice([(1, 2), (2, 1), (1, 3), (2, 2)])
    t = list(start)
    while len(t) < 7:
        t.append(t[-1] * t[-2])
    return t[:6], t[6], "каждое число — произведение двух предыдущих"


def _alt_mul2(rng):
    p, q = rng.choice([(2, 3), (3, 2)]), rng.randint(1, 3)
    x = rng.randint(1, 3)
    t = [x]
    for i in range(6):
        t.append(t[-1] * p[i % 2] - q)
    return t[:6], t[6], f"по очереди × {p[0]} и × {p[1]}, и каждый раз − {q}"


# key: (b, generator)
FAMILIES = {
    "arith": (-2.6, _arith),
    "arith_dec": (-2.1, _arith_dec),
    "geom": (-1.7, _geom),
    "alt2": (-1.1, _alt2),
    "arith2": (-0.9, _arith2),
    "alt2_pm": (-0.7, _alt2_pm),
    "interleave": (-0.5, _interleave),
    "squares": (-0.2, _squares),
    "fib": (-0.2, _fib),
    "linrec": (0.3, _linrec),
    "diffgeom": (0.5, _diffgeom),
    "altops": (0.6, _altops),
    "cubes": (0.7, _cubes),
    "multinc": (0.8, _multinc),
    "interleave_mixed": (1.1, _interleave_mixed),
    "trib": (1.3, _trib),
    "arith3": (1.4, _arith3),
    "rec2": (1.5, _rec2),
    "period3": (1.7, _period3),
    "lin_n": (1.8, _lin_n),
    "diff_fib": (2.0, _diff_fib),
    "prod_prev": (2.1, _prod_prev),
    "alt_mul2": (2.4, _alt_mul2),
}
B_MIN = min(b for b, _ in FAMILIES.values())
B_MAX = max(b for b, _ in FAMILIES.values())


# ---------- solver ----------

def _diffs(t):
    return [b - a for a, b in zip(t, t[1:])]


def _const(xs):
    return len(xs) >= 2 and all(x == xs[0] for x in xs)


def _simple(fr: Fraction) -> bool:
    return fr.denominator <= 3 and abs(fr) <= 10


def predictions(t: list[int]) -> set:
    """Next term predicted by every simple rule family that fits all terms."""
    preds = set()
    # polynomials: constant differences of order 1..3
    rows = [t]
    for _ in range(3):
        rows.append(_diffs(rows[-1]))
        if len(rows[-1]) >= 3 and _const(rows[-1]):
            nxt = rows[-1][-1]
            for r in reversed(rows[:-1]):
                nxt = r[-1] + nxt
            preds.add(nxt)
            break
    # x[n+1] = k·x[n] + m (geometric when m = 0)
    for i in range(len(t) - 2):
        if t[i + 1] != t[i]:
            k = Fraction(t[i + 2] - t[i + 1], t[i + 1] - t[i])
            m = t[i + 1] - k * t[i]
            if _simple(k) and all(t[j + 1] == k * t[j] + m for j in range(len(t) - 1)):
                v = k * t[-1] + m
                if v.denominator == 1:
                    preds.add(int(v))
            break
    # x[n+2] = p·x[n+1] + q·x[n] (+ r): Fibonacci-like
    for with_r in (False, True):
        n_par = 3 if with_r else 2
        if len(t) < n_par + 3:
            continue
        for p, q in itertools.product(range(-3, 4), repeat=2):
            if with_r:
                r = t[2] - p * t[1] - q * t[0]
            else:
                r = 0
            if all(t[j + 2] == p * t[j + 1] + q * t[j] + r for j in range(len(t) - 2)):
                preds.add(p * t[-1] + q * t[-2] + r)
    # x[n] = x[n-1] + x[n-2] + x[n-3]
    if len(t) >= 5 and all(t[j + 3] == t[j + 2] + t[j + 1] + t[j] for j in range(len(t) - 3)):
        preds.add(t[-1] + t[-2] + t[-3])
    # x[n] = x[n-1]·x[n-2]
    if len(t) >= 5 and all(t[j + 2] == t[j + 1] * t[j] for j in range(len(t) - 2)):
        preds.add(t[-1] * t[-2])
    # two-step: a rule on the differences (geometric, Fibonacci, period 2)
    d = _diffs(t)
    if len(d) >= 4:
        for sub in _small_rules(d):
            preds.add(t[-1] + sub)
    # period 2: alternating differences or alternating ratios; interleaved series
    if len(t) >= 5:
        if d[0::2] and d[1::2] and _const(d[0::2]) and _const(d[1::2]):
            preds.add(t[-1] + d[-2])
        even, odd = t[0::2], t[1::2]
        nxt_is_even = len(t) % 2 == 0
        for series in ((even,) if nxt_is_even else (odd,)):
            if len(series) >= 3:
                for v in _small_rules(series, absolute=True):
                    preds.add(v)
        # alternating linear maps x→a·x+b, x→c·x+e
        if len(t) >= 6:
            fits = _alt_maps(t)
            preds |= fits
    return preds


def _small_rules(xs, absolute=False):
    """Next value of xs by arithmetic, geometric or Fibonacci rules (returned as next element)."""
    out = set()
    if len(xs) < 3:
        return out
    dd = _diffs(xs)
    if _const(dd):
        out.add(xs[-1] + dd[0])
    if all(x != 0 for x in xs[:-1]):
        r = Fraction(xs[1], xs[0])
        if _simple(r) and all(Fraction(xs[i + 1], xs[i]) == r for i in range(len(xs) - 1)):
            v = xs[-1] * r
            if v.denominator == 1:
                out.add(int(v))
    if len(xs) >= 4 and all(xs[i + 2] == xs[i + 1] + xs[i] for i in range(len(xs) - 2)):
        out.add(xs[-1] + xs[-2])
    return out


def _alt_maps(t):
    """x[2i+1] = a·x[2i] + b and x[2i+2] = c·x[2i+1] + e, small integer a, c."""
    out = set()
    for a in (1, 2, 3):
        b = t[1] - a * t[0]
        if not all(t[j + 1] == a * t[j] + b for j in range(0, len(t) - 1, 2)):
            continue
        for c in (1, 2, 3):
            e = t[2] - c * t[1]
            if all(t[j + 1] == c * t[j] + e for j in range(1, len(t) - 1, 2)):
                nxt = (a * t[-1] + b) if (len(t) - 1) % 2 == 0 else (c * t[-1] + e)
                out.add(nxt)
    return out


# ---------- item ----------

def generate(rng: random.Random, target_b: float | None = None, family: str | None = None,
             avoid: set | None = None) -> dict:
    if family is None:
        keys = sorted(FAMILIES, key=lambda k: abs(FAMILIES[k][0] - target_b))
        near = [k for k in keys if abs(FAMILIES[k][0] - target_b) <= 0.45] or keys[:3]
        fresh = [k for k in near if k not in (avoid or set())]
        family = rng.choice(fresh or near)
    b, gen = FAMILIES[family]
    for _ in range(200):
        terms, answer, why = gen(rng)
        if max(terms + [answer]) > MAX_VALUE or min(terms + [answer]) < 0:
            continue
        preds = predictions(terms)
        if preds - {answer}:
            continue
        break
    else:
        raise RuntimeError(f"no unique series for {family}")
    big = max(terms + [answer])
    bb = b + (0.15 if big > 500 else 0.0) + (0.15 if big > 1200 else 0.0)
    return {"terms": terms, "answer": answer, "why": why, "family": family, "key": family,
            "a": A_PARAM, "b": round(bb, 2), "c": C_PARAM}


def practice(rng: random.Random) -> dict:
    d = rng.choice([3, 4, 5])
    a = rng.randint(2, 9)
    terms = [a + i * d for i in range(6)]
    return {"terms": terms, "answer": a + 6 * d, "why": f"каждое следующее число больше на {d}",
            "family": "practice", "key": "practice", "a": A_PARAM, "b": -3.0, "c": 0.0}


def check(item: dict, text: str) -> tuple[bool, int | None]:
    """Parse a typed answer: (is_correct, parsed number or None if it is not a number)."""
    s = (text or "").strip().replace(" ", "").replace("−", "-").replace("—", "-").rstrip(".")
    try:
        v = int(s)
    except ValueError:
        return False, None
    return v == item["answer"], v


def explain(item: dict) -> str:
    why = item["why"]
    return why[:1].upper() + why[1:] + f". Ответ: {item['answer']}."


# ---------- rendering ----------

def render(item: dict, reveal: bool = False) -> bytes:
    terms = [str(x) for x in item["terms"]] + [str(item["answer"]) if reveal else "?"]
    n = len(terms)
    W, H = 1080, 560
    gap = 14
    box = min(150, (W - 80 - gap * (n - 1)) // n)
    total = n * box + (n - 1) * gap
    x0 = (W - total) // 2
    y0 = (H - box) // 2 + 20
    S = R.SS
    img = Image.new("RGB", (W * S, H * S), R.BG)
    d = ImageDraw.Draw(img)
    longest = max(terms, key=len)
    f = R.fit_font(d, longest, (box - 22) * S, int(box * 0.42) * S, "semibold", min_size=24 * S)
    R.draw_centered(d, W * S / 2, 92 * S, "Какое число следующее?", R.font(34 * S, "medium"), fill=R.MUTED)
    for i, t in enumerate(terms):
        x = (x0 + i * (box + gap)) * S
        y = y0 * S
        last = i == n - 1
        card, border = (R.ACCENT_SOFT, R.ACCENT) if last and not reveal else \
            (("#EBFBEE", R.GOOD) if last else (R.CARD, R.BORDER))
        d.rounded_rectangle([x, y, x + box * S, y + box * S], radius=18 * S, fill=card, outline=border,
                            width=(4 if last else 3) * S)
        color = R.ACCENT if last and not reveal else (R.GOOD if last else R.INK)
        R.draw_centered(d, x + box * S / 2, y + box * S / 2, t, f, fill=color)
    return R.png(img.resize((W, H), Image.LANCZOS))
