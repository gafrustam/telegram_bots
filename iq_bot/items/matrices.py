"""Raven-style 3×3 matrices (fluid reasoning, Gf).

Generation follows the rule taxonomy of Carpenter, Just & Shell (1990): constant in a row, quantitative
progression, distribution of three values, figure addition/subtraction (here: count arithmetic) and logical
operations on sets of elements (OR / AND / XOR / minus, as in the Sandia matrices, Matzen et al. 2010).
All rules run along the rows.

Quality control:
- a solver checks every attribute against all rule families (rows and columns); an item is rejected if any
  family that fits the eight visible cells predicts a different missing value — the answer is unique;
- the 8 options come from an attribute bisection tree (I-RAVEN, Hu et al. 2021): each attribute value of the
  correct answer appears in exactly half (or a quarter) of the options, so options alone don't give it away.

Difficulty b (logit, young-adult reference scale) is predicted from the rules (LLTM-style), anchored to the
Sandia norming data (80 adults, 840 items: 1 relation 87 % correct, 2 relations 74 %, 3 relations 55 %,
logic 38 %; sample assumed +0.5 SD above the reference).
"""

import itertools
import random

from PIL import Image, ImageDraw

import render as R

A_PARAM = 1.4
TIME_LIMIT = 120
N_OPTIONS = 8

SHAPES = ["circle", "triangle", "square", "pentagon", "hexagon", "diamond"]
SIZE_F = [0.34, 0.46, 0.58, 0.70, 0.82]

SPECS = {
    "center": {"shape": ("cat", SHAPES), "sides": ("ord", [3, 4, 5, 6]), "angle": ("cyc", list(range(8))),
               "size": ("ord", [0, 1, 2, 3, 4]), "fill": ("ord", [0, 1, 2, 3])},
    "grid": {"count": ("ord", list(range(1, 10))), "pos": ("set", 9),
             "oshape": ("cat", ["circle", "square", "triangle", "diamond"]), "ofill": ("ord", [0, 1, 2, 3])},
    "nested": {"outer": ("cat", ["circle", "square", "hexagon", "diamond", "pentagon"]),
               "inner": ("cat", ["circle", "triangle", "square", "diamond"]), "ifill": ("ord", [0, 1, 2, 3])},
    "lines": {"lines": ("set", 8), "dot": ("ord", [0, 1, 2, 3])},
}

# logit costs of rules (see module docstring); BASE + costs − SUBADD·(n−1)
BASE = -2.3
SUBADD = 0.25
COST = {"const": 0.65, "dist3": 1.10, "prog1": 0.85, "prog2": 1.05, "add": 1.6, "sub": 1.8,
        "or": 3.1, "and": 3.6, "xor": 3.8, "minus": 3.4}
EXTRA = {("sides", "prog"): 0.3, ("angle", "prog"): 0.1, ("pos", "dist3"): 0.3, ("lines", "dist3"): 0.3,
         ("pos", "const"): 0.2, ("lines", "const"): 0.2}
LAYOUT_EXTRA = {"center": 0.0, "grid": 0.1, "nested": 0.2, "lines": 0.0}
LOGIC = ("or", "and", "xor", "minus")

OPS = {
    "or": lambda a, b: a | b,
    "and": lambda a, b: a & b,
    "xor": lambda a, b: a ^ b,
    "minus": lambda a, b: a - b,
    "rminus": lambda a, b: b - a,
}

CANON = {1: [4], 2: [2, 6], 3: [2, 4, 6], 4: [0, 2, 6, 8], 5: [0, 2, 4, 6, 8], 6: [0, 2, 3, 5, 6, 8],
         7: [0, 2, 3, 4, 5, 6, 8], 8: [0, 1, 2, 3, 5, 6, 7, 8], 9: list(range(9))}

STROKES = [((0.14, 0.5), (0.86, 0.5)), ((0.5, 0.14), (0.5, 0.86)), ((0.14, 0.14), (0.86, 0.86)),
           ((0.86, 0.14), (0.14, 0.86)), ((0.14, 0.14), (0.86, 0.14)), ((0.14, 0.86), (0.86, 0.86)),
           ((0.14, 0.14), (0.14, 0.86)), ((0.86, 0.14), (0.86, 0.86))]


# ---------- recipes ----------

def rules_for(attr: str, kind: str) -> list[str]:
    if kind == "cat":
        return ["const", "dist3"]
    if kind == "set":
        return ["const", "dist3", *LOGIC]
    if kind == "cyc":
        return ["const", "dist3", "prog+1", "prog-1", "prog+2"]
    rules = ["const", "dist3", "prog+1", "prog-1"]
    if attr in ("count", "size"):
        rules += ["prog+2", "prog-2"]
    if attr == "count":
        rules += ["add", "sub"]
    return rules


def rule_cost(attr: str, rule: str) -> float:
    if rule.startswith("prog"):
        return COST["prog2" if rule.endswith("2") else "prog1"] + EXTRA.get((attr, "prog"), 0.0)
    return COST[rule] + EXTRA.get((attr, rule), 0.0)


def recipe_b(layout: str, rules: dict) -> float:
    n = len(rules)
    return round(BASE + LAYOUT_EXTRA[layout] + sum(rule_cost(a, r) for a, r in rules.items())
                 - SUBADD * (n - 1), 2)


def _enumerate() -> list[dict]:
    out = []

    def add(layout, present, rules):
        if not rules or len(rules) > 3:
            return
        if sum(r in LOGIC for r in rules.values()) > 1:
            return
        out.append({"layout": layout, "present": present, "rules": rules, "b": recipe_b(layout, rules)})

    def assignments(attrs, layout):
        """All ways to give each attr either no rule or one of its rules."""
        spec = SPECS[layout]
        choices = [[None] + rules_for(a, spec[a][0]) for a in attrs]
        for combo in itertools.product(*choices):
            yield {a: r for a, r in zip(attrs, combo) if r}

    for form in ("shape", "sides", "angle"):
        present = [form, "size", "fill"]
        for rules in assignments(present, "center"):
            if form != "shape" and form not in rules:
                continue          # a constant polygon/arrow is just a shape
            add("center", present, rules)
    for form in ("count", "pos"):
        present = [form, "oshape", "ofill"]
        for rules in assignments(present, "grid"):
            if form in rules:
                add("grid", present, rules)
    present = ["outer", "inner", "ifill"]
    for rules in assignments(present, "nested"):
        add("nested", present, rules)
    for lr in rules_for("lines", "set"):
        add("lines", ["lines"], {"lines": lr})
        for dr in rules_for("dot", "ord"):
            add("lines", ["lines", "dot"], {"lines": lr, "dot": dr})
    return out


RECIPES = _enumerate()
B_MIN = min(r["b"] for r in RECIPES)
B_MAX = max(r["b"] for r in RECIPES)


# ---------- values ----------

def _subset(rng, n, lo, hi):
    return frozenset(rng.sample(range(n), rng.randint(lo, hi)))


def _set_sizes(attr):
    return (2, 4) if attr == "lines" else (2, 5)


def gen_values(rng: random.Random, attr: str, kind: str, dom, rule: str | None):
    """3×3 grid (list of rows) of values of one attribute under a rule (None = constant everywhere)."""
    if kind == "set":
        lo, hi = _set_sizes(attr)
        if rule is None:
            v = _subset(rng, dom, lo, hi)
            return [[v] * 3 for _ in range(3)]
        if rule in ("const", "dist3"):
            vals = []
            while len(vals) < 3:
                s = _subset(rng, dom, lo, hi)
                if s not in vals:
                    vals.append(s)
        else:
            rows = []
            for _ in range(200):
                a, b = _subset(rng, dom, lo, hi), _subset(rng, dom, lo, hi)
                c = OPS[rule](a, b)
                if a != b and c and c != a and c != b and (a, b, c) not in rows:
                    rows.append((a, b, c))
                    if len(rows) == 3:
                        return [list(r) for r in rows]
            raise ValueError("logic rows")
    elif rule is None:
        v = rng.choice(dom)
        return [[v] * 3 for _ in range(3)]
    elif rule in ("const", "dist3"):
        vals = rng.sample(dom, 3)
    elif rule.startswith("prog"):
        k = int(rule[4:])
        if kind == "cyc":
            starts = list(range(8))
        else:
            starts = [s for s in dom if s + 2 * k in dom and s + k in dom]
        same = rng.random() < 0.35
        s0 = rng.choice(starts)
        rows = []
        for r in range(3):
            s = s0 if same else rng.choice(starts)
            row = [s, s + k, s + 2 * k]
            rows.append([v % 8 for v in row] if kind == "cyc" else row)
        return rows
    elif rule in ("add", "sub"):
        rows = []
        while len(rows) < 3:
            a, b = rng.randint(1, 8), rng.randint(1, 8)
            c = a + b if rule == "add" else a - b
            if 1 <= c <= 9 and [a, b, c] not in rows:
                rows.append([a, b, c])
        return rows
    else:
        raise ValueError(rule)
    if rule == "const":
        return [[vals[r]] * 3 for r in range(3)]
    shift = rng.choice([1, 2])
    return [[vals[(c + r * shift) % 3] for c in range(3)] for r in range(3)]


# ---------- solver: is the missing value unique? ----------

def predictions(V, kind) -> set:
    """Missing value V[2][2] predicted by every rule family (rows and columns) that fits the visible cells."""
    preds = set()
    for M in (V, [list(col) for col in zip(*V)]):       # rows, then columns
        r0, r1, r2 = M
        if r0[0] == r0[1] == r0[2] and r1[0] == r1[1] == r1[2] and r2[0] == r2[1]:
            preds.add(r2[0])
        s0 = set(r0)
        if len(s0) == 3 and s0 == set(r1) and r2[0] != r2[1] and {r2[0], r2[1]} <= s0:
            preds.add(next(iter(s0 - {r2[0], r2[1]})))
        if kind in ("ord", "cyc"):
            step = (lambda a, b: (b - a) % 8) if kind == "cyc" else (lambda a, b: b - a)
            d = step(r0[0], r0[1])
            if d and all(step(r[0], r[1]) == d and step(r[1], r[2]) == d for r in (r0, r1)) \
                    and step(r2[0], r2[1]) == d:
                preds.add((r2[1] + d) % 8 if kind == "cyc" else r2[1] + d)
            if kind == "ord":
                if all(r[2] == r[0] + r[1] for r in (r0, r1)):
                    preds.add(r2[0] + r2[1])
                if all(r[2] == r[0] - r[1] for r in (r0, r1)):
                    preds.add(r2[0] - r2[1])
        if kind == "set":
            for op in OPS.values():
                if all(op(r[0], r[1]) == r[2] for r in (r0, r1)):
                    preds.add(op(r2[0], r2[1]))
    return preds


# ---------- answer options: attribute bisection tree ----------

def alternatives(rng, attr, kind, dom, V) -> list:
    """Plausible wrong values for the missing cell, most plausible first."""
    ans = V[2][2]
    if kind == "set":
        a, b = V[2][0], V[2][1]
        cands = [OPS[o](a, b) for o in OPS] + [a, b]
        near = [ans ^ {e} for e in range(dom)]
        rng.shuffle(near)
        cands += near
        cands = [c for c in cands if c]
    elif kind == "cat":
        seen = [v for row in V for v in row]
        rest = [v for v in dom if v not in seen]
        rng.shuffle(rest)
        cands = list(dict.fromkeys(seen)) + rest
    else:
        if kind == "cyc":
            cands = [(ans + k) % 8 for k in (1, -1, 2, -2, 4, 3, -3)]
        else:
            seen = [v for row in V for v in row]
            cands = [ans + 1, ans - 1, ans + 2, ans - 2] + seen + [ans + 3, ans - 3, ans + 4, ans - 4] + list(dom)
            cands = [c for c in cands if c in dom]
    out = []
    for c in cands:
        if c != ans and c not in out:
            out.append(c)
    return out


def build_options(rng, item: dict) -> tuple[list[dict], int]:
    layout = item["layout"]
    spec = SPECS[layout]
    grids = item["grids"]
    answer = {a: grids[a][2][2] for a in grids}
    ruled = list(item["rules"])
    rng.shuffle(ruled)
    alts = {a: alternatives(rng, a, spec[a][0], spec[a][1], grids[a]) for a in grids}
    levels = []
    if len(ruled) >= 3:
        levels = [(a, [answer[a], alts[a][rng.randrange(min(2, len(alts[a])))]]) for a in ruled[:3]]
    elif len(ruled) == 2:
        big, small = sorted(ruled, key=lambda a: -len(alts[a]))
        levels = [(big, [answer[big]] + alts[big][:3]), (small, [answer[small], alts[small][0]])]
    else:
        a = ruled[0]
        if len(alts[a]) >= 7:
            levels = [(a, [answer[a]] + alts[a][:7])]
        else:
            other = next(x for x in grids if x not in item["rules"])
            levels = [(a, [answer[a]] + alts[a][:3]), (other, [answer[other], alts[other][0]])]
    options = []
    for combo in itertools.product(*[vals for _, vals in levels]):
        opt = dict(answer)
        for (attr, _), v in zip(levels, combo):
            opt[attr] = v
        options.append(opt)
    rng.shuffle(options)
    correct = options.index(answer)
    return options, correct


# ---------- item ----------

def generate(rng: random.Random, target_b: float | None = None, recipe: dict | None = None,
             avoid: set | None = None) -> dict:
    """A new item close to target_b (or from the given recipe)."""
    if recipe is None:
        pool = sorted(RECIPES, key=lambda r: abs(r["b"] - target_b))
        near = [r for r in pool if abs(r["b"] - target_b) <= 0.35] or pool[:6]
        fresh = [r for r in near if recipe_key(r) not in (avoid or set())]
        recipe = rng.choice(fresh or near)
    spec = SPECS[recipe["layout"]]
    for _ in range(300):
        grids = {}
        for attr in recipe["present"]:
            kind, dom = spec[attr]
            grids[attr] = gen_values(rng, attr, kind, dom, recipe["rules"].get(attr))
        if all(predictions(grids[a], spec[a][0]) == {grids[a][2][2]} for a in grids):
            break
    else:
        raise RuntimeError("could not generate a unique matrix")
    item = {"layout": recipe["layout"], "rules": dict(recipe["rules"]), "grids": grids}
    options, correct = build_options(rng, item)
    n_alt = len({tuple(sorted((k, str(v)) for k, v in o.items())) for o in options})
    assert n_alt == N_OPTIONS, "options must be distinct"
    item.update({"options": options, "correct": correct, "a": A_PARAM, "b": recipe["b"],
                 "key": recipe_key(recipe)})
    # with one rule and a 4×2 answer set, half of the options are wrong at a glance: guessing is easier
    item["c"] = 1 / 8 if len(recipe["rules"]) >= 2 or _single_attr_8(item) else 1 / 4
    return item


def _single_attr_8(item) -> bool:
    """One-rule item whose 8 options differ only in the ruled attribute (no trivially wrong options)."""
    ruled = next(iter(item["rules"]))
    return all(all(o[a] == item["options"][0][a] for a in o if a != ruled) for o in item["options"])


def recipe_key(recipe: dict) -> str:
    return recipe["layout"] + ":" + ",".join(f"{a}={r}" for a, r in sorted(recipe["rules"].items()))


PRACTICE_RECIPE = {"layout": "center", "present": ["shape", "size", "fill"], "rules": {"size": "prog+1"},
                   "b": recipe_b("center", {"size": "prog+1"})}


def practice(rng: random.Random) -> dict:
    return generate(rng, recipe=PRACTICE_RECIPE)


# ---------- JSON ----------

def to_json(item: dict) -> dict:
    def enc(v):
        return sorted(v) if isinstance(v, frozenset) else v
    out = dict(item)
    out["grids"] = {a: [[enc(v) for v in row] for row in g] for a, g in item["grids"].items()}
    out["options"] = [{a: enc(v) for a, v in o.items()} for o in item["options"]]
    return out


def from_json(data: dict) -> dict:
    sets = {a for a in data["grids"] if SPECS[data["layout"]][a][0] == "set"}
    item = dict(data)
    item["grids"] = {a: [[frozenset(v) if a in sets else v for v in row] for row in g]
                     for a, g in data["grids"].items()}
    item["options"] = [{a: frozenset(v) if a in sets else v for a, v in o.items()} for o in data["options"]]
    return item


# ---------- explanation ----------

# (name, plural?) for the explanation shown after practice items
NAMES = {"shape": ("форма", 0), "sides": ("число сторон", 0), "angle": ("поворот", 0), "size": ("размер", 0),
         "fill": ("цвет", 0), "count": ("число фигур", 0), "pos": ("расположение фигур", 0),
         "oshape": ("форма фигур", 0), "ofill": ("цвет фигур", 0), "outer": ("внешняя фигура", 0),
         "inner": ("внутренняя фигура", 0), "ifill": ("цвет внутренней фигуры", 0), "lines": ("линии", 1),
         "dot": ("цвет кружка", 0)}


def explain(item: dict) -> str:
    parts = []
    for attr, rule in item["rules"].items():
        name, plural = NAMES[attr]
        if rule == "const":
            parts.append(f"{name} не меняются внутри строки" if plural else f"{name} не меняется внутри строки")
        elif rule == "dist3":
            parts.append(f"{name}: в каждой строке три варианта, каждый по разу")
        elif rule.startswith("prog"):
            k = int(rule[4:])
            if attr == "angle":
                way = "по часовой стрелке" if k > 0 else "против часовой стрелки"
                parts.append(f"фигура поворачивается на {45 * abs(k)}° {way}")
            elif attr in ("fill", "ifill", "ofill", "dot"):
                parts.append(f"{name} темнеет слева направо" if k > 0 else f"{name} светлеет слева направо")
            elif attr == "sides":
                parts.append("у фигуры на одну сторону больше в каждой следующей клетке" if k > 0
                             else "у фигуры на одну сторону меньше в каждой следующей клетке")
            else:
                more = "растёт" if k > 0 else "уменьшается"
                step = f" на {abs(k)}" if attr == "count" else ""
                parts.append(f"{name} {more}{step} слева направо")
        elif rule == "add":
            parts.append("фигур в третьей клетке столько, сколько в первых двух вместе")
        elif rule == "sub":
            parts.append("фигур в третьей клетке: в первой минус во второй")
        elif rule == "or":
            parts.append("третья клетка — наложение первых двух")
        elif rule == "and":
            parts.append("в третьей клетке остаётся только общее у первых двух")
        elif rule == "xor":
            parts.append("в третьей клетке — только то, что есть ровно в одной из первых двух")
        elif rule == "minus":
            parts.append("третья клетка — первая без того, что есть во второй")
    text = "; ".join(parts)
    return text[:1].upper() + text[1:] + "."


# ---------- rendering ----------

def draw_cell(d: ImageDraw.ImageDraw, S: int, layout: str, v: dict):
    cx = cy = S / 2
    w = max(3, round(S * 0.022))
    if layout == "center":
        size = SIZE_F[v["size"]] * S * 0.92
        fill = R.FILLS[v["fill"]]
        if "angle" in v:
            R.draw_shape(d, "pointer", cx, cy, size, fill, width=w, angle=45 * v["angle"])
        elif "sides" in v:
            R.draw_shape(d, R.SIDES_SHAPE[v["sides"]], cx, cy, size, fill, width=w)
        else:
            R.draw_shape(d, v["shape"], cx, cy, size, fill, width=w)
    elif layout == "grid":
        slots = sorted(v["pos"]) if "pos" in v else CANON[v["count"]]
        for s in slots:
            x, y = (0.2 + 0.3 * (s % 3)) * S, (0.2 + 0.3 * (s // 3)) * S
            R.draw_shape(d, v["oshape"], x, y, 0.2 * S, R.FILLS[v["ofill"]], width=max(3, round(S * 0.016)))
    elif layout == "nested":
        R.draw_shape(d, v["outer"], cx, cy, 0.80 * S, "#FFFFFF", width=w)
        R.draw_shape(d, v["inner"], cx, cy, 0.34 * S, R.FILLS[v["ifill"]], width=w)
    elif layout == "lines":
        lw = max(3, round(S * 0.03))
        for k in sorted(v["lines"]):
            (x0, y0), (x1, y1) = STROKES[k]
            d.line([(x0 * S, y0 * S), (x1 * S, y1 * S)], fill=R.INK, width=lw)
            for x, y in ((x0, y0), (x1, y1)):
                d.ellipse([x * S - lw / 2, y * S - lw / 2, x * S + lw / 2, y * S + lw / 2], fill=R.INK)
        if "dot" in v:
            R.draw_shape(d, "circle", cx, cy, 0.30 * S, R.FILLS[v["dot"]], width=w)


def _cell_image(layout, values, px, border=R.BORDER, card=R.CARD):
    img, d, S = R.tile(px, border=border, card=card, border_w=0.012 if border == R.BORDER else 0.024)
    draw_cell(d, S, layout, values)
    return R.finish(img, px)


def _question_tile(px):
    img, d, S = R.tile(px, border=R.ACCENT, card=R.ACCENT_SOFT, border_w=0.016)
    R.draw_centered(d, S / 2, S / 2, "?", R.font(int(S * 0.42), "bold"), fill=R.ACCENT)
    return R.finish(img, px)


def render(item: dict, reveal: int | None = None, chosen: int | None = None) -> bytes:
    """PNG of the item. reveal = index of the correct option to show (practice feedback)."""
    W, C, G = 1080, 250, 12
    T, TG, LABEL = 226, 20, 54
    top = 40
    mx = (W - (3 * C + 2 * G)) // 2
    ox = (W - (4 * T + 3 * TG)) // 2
    oy = top + 3 * C + 2 * G + 44
    H = oy + 2 * (T + LABEL) + 4
    img = Image.new("RGB", (W, H), R.BG)
    grids = item["grids"]
    for r in range(3):
        for c in range(3):
            x, y = mx + c * (C + G), top + r * (C + G)
            if (r, c) == (2, 2):
                if reveal is None:
                    img.paste(_question_tile(C), (x, y))
                else:
                    img.paste(_cell_image(item["layout"], item["options"][reveal], C, border=R.GOOD), (x, y))
            else:
                img.paste(_cell_image(item["layout"], {a: g[r][c] for a, g in grids.items()}, C), (x, y))
    d = ImageDraw.Draw(img)
    f = R.font(34, "semibold")
    for i, opt in enumerate(item["options"]):
        x = ox + (i % 4) * (T + TG)
        y = oy + (i // 4) * (T + LABEL)
        border = R.BORDER
        if reveal is not None and i == reveal:
            border = R.GOOD
        elif chosen is not None and i == chosen:
            border = R.BAD
        img.paste(_cell_image(item["layout"], opt, T, border=border), (x, y))
        color = R.GOOD if reveal is not None and i == reveal else R.MUTED
        R.draw_centered(d, x + T / 2, y + T + LABEL / 2 - 2, str(i + 1), f, fill=color)
    return R.png(img)
