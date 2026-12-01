"""Paper folding (visualization, Gv), in the format of the ETS Paper Folding Test (VZ-2).

A square sheet is folded 1–4 times, then punched; which option shows the unfolded sheet?
Spatial visualization tasks like this one load on g more than speeded mental rotation and show much
smaller sex differences (Voyer, Voyer & Bryden 1995: visualization d ≈ 0.2 vs mental rotation d ≈ 0.6–0.7),
which is why the battery uses folding rather than rotation.

Geometry is exact: the folded sheet is a stack of convex layers, each with an affine map back to the
flat sheet; a punch makes a hole in every layer it pierces. Every fold adds holes when unfolded (a fold
the punch misses is just noise). Distractors are typical reasoning errors: a fold not unfolded, a fold
unfolded across the wrong crease, only the top layer pierced (or every layer), the pattern mirrored or
turned. Any two options differ at a glance — a look-alike pair would test eyesight, not visualization.
Difficulty grows with the number and kind of folds, punches that pierce only part of the stack,
and two punches.
"""

import math
import random

from PIL import Image, ImageDraw

import render as R

A_PARAM = 1.3
C_PARAM = 0.2
TIME_LIMIT = 75
N_OPTIONS = 5
HOLE_R = 0.038
CLEAR = 0.065          # distance from a punch to any layer edge
SAME = 0.12            # holes closer than this are "the same place" when options are compared
MIN_SHIFT = 0.2        # two options differ by at least one hole this far (in sheet widths) from the other's
GRID = [(2 * i + 1) / 32 for i in range(16)]   # fold lines lie on the 1/16 grid: mirrors stay on this grid

SQUARE = [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)]
IDENT = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0)      # affine (a, b, c, d, e, f): x' = a x + b y + c, y' = d x + e y + f


# ---------- geometry ----------

def side(line, p):
    a, b, c = line
    return a * p[0] + b * p[1] + c


def clip(poly, line, keep_positive=True):
    """Part of a convex polygon on one side of a line (Sutherland–Hodgman for one edge)."""
    out = []
    sgn = 1 if keep_positive else -1
    n = len(poly)
    for i in range(n):
        p, q = poly[i], poly[(i + 1) % n]
        sp, sq = sgn * side(line, p), sgn * side(line, q)
        if sp >= -1e-12:
            out.append(p)
        if (sp > 1e-12 and sq < -1e-12) or (sp < -1e-12 and sq > 1e-12):
            t = sp / (sp - sq)
            out.append((p[0] + t * (q[0] - p[0]), p[1] + t * (q[1] - p[1])))
    return out if area(out) > 1e-9 else []


def area(poly):
    if len(poly) < 3:
        return 0.0
    return abs(sum(poly[i][0] * poly[(i + 1) % len(poly)][1] - poly[(i + 1) % len(poly)][0] * poly[i][1]
                   for i in range(len(poly)))) / 2


def reflect_point(line, p):
    a, b, c = line
    k = 2 * side(line, p) / (a * a + b * b)
    return (p[0] - k * a, p[1] - k * b)


def reflect_affine(line):
    a, b, c = line
    n2 = a * a + b * b
    # x' = x - 2a(ax+by+c)/n2, y' = y - 2b(ax+by+c)/n2
    return (1 - 2 * a * a / n2, -2 * a * b / n2, -2 * a * c / n2,
            -2 * a * b / n2, 1 - 2 * b * b / n2, -2 * b * c / n2)


def compose(t, u):
    """t ∘ u (apply u first)."""
    a, b, c, d, e, f = t
    A, B, C, D, E, F = u
    return (a * A + b * D, a * B + b * E, a * C + b * F + c, d * A + e * D, d * B + e * E, d * C + e * F + f)


def apply(t, p):
    a, b, c, d, e, f = t
    return (a * p[0] + b * p[1] + c, d * p[0] + e * p[1] + f)


def inside_clear(poly, p, clear):
    """+1 inside with clearance, -1 outside with clearance, 0 too close to an edge."""
    n = len(poly)
    dmin = float("inf")
    inside = True
    # orientation-independent test for a convex polygon
    sign = None
    for i in range(n):
        (x0, y0), (x1, y1) = poly[i], poly[(i + 1) % n]
        cross = (x1 - x0) * (p[1] - y0) - (y1 - y0) * (p[0] - x0)
        s = cross > 0
        if abs(cross) > 1e-12:
            if sign is None:
                sign = s
            elif s != sign:
                inside = False
        dx, dy = x1 - x0, y1 - y0
        L2 = dx * dx + dy * dy
        t = max(0.0, min(1.0, ((p[0] - x0) * dx + (p[1] - y0) * dy) / L2))
        dmin = min(dmin, math.hypot(p[0] - (x0 + t * dx), p[1] - (y0 + t * dy)))
    if dmin < clear:
        return 0
    return 1 if inside else -1


def bbox(poly):
    xs, ys = [p[0] for p in poly], [p[1] for p in poly]
    return min(xs), min(ys), max(xs), max(ys)


def centroid(poly):
    return sum(p[0] for p in poly) / len(poly), sum(p[1] for p in poly) / len(poly)


# ---------- folds ----------

def _is_rect(poly):
    x0, y0, x1, y1 = bbox(poly)
    return len(poly) == 4 and abs(area(poly) - (x1 - x0) * (y1 - y0)) < 1e-9


def _is_right_isosceles(poly):
    x0, y0, x1, y1 = bbox(poly)
    return len(poly) == 3 and abs(x1 - x0 - (y1 - y0)) < 1e-9 and abs(area(poly) - (x1 - x0) ** 2 / 2) < 1e-9


def candidate_folds(outline):
    """(kind, line) pairs; the negative side of the line is folded over the positive side.
    Center folds always; quarter folds only on rectangles; diagonal folds only on squares and
    right isosceles triangles — so the sheet keeps clean, readable shapes."""
    x0, y0, x1, y1 = bbox(outline)
    w, h = x1 - x0, y1 - y0
    xc, yc = (x0 + x1) / 2, (y0 + y1) / 2
    lines = [("center", (1.0, 0.0, -xc)), ("center", (0.0, 1.0, -yc))]
    if _is_rect(outline):
        if w >= 0.49:
            lines += [("quarter", (1.0, 0.0, -(x0 + w / 4))), ("quarter", (1.0, 0.0, -(x1 - w / 4)))]
        if h >= 0.49:
            lines += [("quarter", (0.0, 1.0, -(y0 + h / 4))), ("quarter", (0.0, 1.0, -(y1 - h / 4)))]
    if (_is_rect(outline) and abs(w - h) < 1e-9) or _is_right_isosceles(outline):
        lines += [("diag", (1.0, -1.0, -(xc - yc))), ("diag", (1.0, 1.0, -(xc + yc)))]
    cands = []
    for kind, line in lines:
        cands += [(kind, line), (kind, tuple(-v for v in line))]
    return cands


def fold_ok(outline, line):
    """The folded part must be smaller and land inside the rest of the sheet."""
    keep = clip(outline, line, True)
    flap = clip(outline, line, False)
    if not keep or not flap:
        return None
    a_keep, a_flap = area(keep), area(flap)
    if a_flap < 0.12 * area(outline) or a_flap > a_keep + 1e-9:
        return None
    kx0, ky0, kx1, ky1 = bbox(keep)
    if a_keep < 0.06 or min(kx1 - kx0, ky1 - ky0) < 0.2:
        return None          # too small to read
    moved = [reflect_point(line, p) for p in flap]
    if any(inside_clear(keep, p, 0.0) < 0 and not _on_boundary(keep, p) for p in moved):
        return None          # the flap would stick out of the sheet
    return keep, flap, moved


def _on_boundary(poly, p, eps=1e-6):
    n = len(poly)
    for i in range(n):
        (x0, y0), (x1, y1) = poly[i], poly[(i + 1) % n]
        dx, dy = x1 - x0, y1 - y0
        L2 = dx * dx + dy * dy
        t = max(0.0, min(1.0, ((p[0] - x0) * dx + (p[1] - y0) * dy) / L2))
        if math.hypot(p[0] - (x0 + t * dx), p[1] - (y0 + t * dy)) < eps:
            return True
    return False


def fold_stack(layers, line, step: int):
    """Fold every layer: parts on the negative side are mirrored and end up on top, in reverse order.
    A layer is (polygon, affine map to the flat sheet, bitmask of the folds that moved it)."""
    keep, moved = [], []
    for poly, t, mask in layers:
        k = clip(poly, line, True)
        f = clip(poly, line, False)
        if k:
            keep.append((k, t, mask))
        if f:
            moved.append(([reflect_point(line, p) for p in f], compose(t, reflect_affine(line)), mask | 1 << step))
    return keep + moved[::-1]


# ---------- item ----------

FOLD_COST = {"center": 0.6, "quarter": 0.9, "diag": 0.9}
BASE = -2.2


def difficulty(kinds, partial: bool, punches: int) -> float:
    n = len(kinds)
    return round(BASE + sum(FOLD_COST[k] for k in kinds) - 0.15 * (n - 1) + (0.4 if partial else 0.0)
                 + 0.4 * (punches - 1), 2)


def _try_build(rng, n_folds, want_partial, punches, kinds_pref=None):
    outline = SQUARE
    layers = [(SQUARE, IDENT, 0)]
    steps = []
    kinds = []
    for i in range(n_folds):
        cands = candidate_folds(outline)
        rng.shuffle(cands)
        if kinds_pref:
            cands.sort(key=lambda kl: kl[0] != kinds_pref[i % len(kinds_pref)])
        for kind, line in cands:
            res = fold_ok(outline, line)
            if not res:
                continue
            keep, flap, moved = res
            folded = fold_stack(layers, line, i)
            if not _can_punch_all(folded, keep, (1 << (i + 1)) - 1):
                continue       # no punch could make every fold so far add holes: try another fold
            steps.append({"before": outline, "after": keep, "flap_from": flap, "flap_to": moved, "line": line})
            layers = folded
            outline = keep
            kinds.append(kind)
            break
        else:
            return None
    # punches
    spots = []
    for x in GRID:
        for y in GRID:
            p = (x, y)
            if inside_clear(outline, p, CLEAR) != 1:
                continue
            states = [inside_clear(poly, p, CLEAR) for poly, _, _ in layers]
            if 0 in states:
                continue
            pierced = [(t, mask) for (poly, t, mask), s in zip(layers, states) if s == 1]
            if pierced:
                spots.append((p, pierced, len(pierced) < len(layers), _cover(pierced)))
    if not spots:
        return None
    rng.shuffle(spots)
    spots.sort(key=lambda s: (s[2] != want_partial, -len(s[1]) if not want_partial else 0))
    every_fold = (1 << n_folds) - 1
    chosen, covered = [], 0
    for p, pierced, part, cover in spots:
        if any(math.dist(p, c[0]) <= 0.14 for c in chosen):
            continue
        if len(chosen) == punches - 1 and covered | cover != every_fold:
            continue           # every fold must add holes when unfolded
        chosen.append((p, pierced, part))
        covered |= cover
        if len(chosen) == punches:
            break
    if len(chosen) < punches:
        return None
    holes = []
    for p, pierced, _ in chosen:
        holes += [apply(t, p) for t, _ in pierced]
    holes = _norm(holes)
    if len(holes) != sum(len(c[1]) for c in chosen) or len(holes) > 8:
        return None          # coinciding holes or a cluttered sheet
    partial = any(c[2] for c in chosen)
    return {"steps": steps, "layers": len(layers), "punch": [c[0] for c in chosen], "holes": holes,
            "kinds": kinds, "partial": partial, "n_punch": punches,
            "_layers": layers, "_chosen": chosen}


def _can_punch_all(layers, outline, every_fold) -> bool:
    """Is there a punch spot that pierces layers moved by every fold so far, with at most 8 holes?"""
    for x in GRID:
        for y in GRID:
            p = (x, y)
            if inside_clear(outline, p, CLEAR) != 1:
                continue
            cover, holes = 0, 0
            for poly, _, mask in layers:
                state = inside_clear(poly, p, CLEAR)
                if state == 0:
                    break
                if state == 1:
                    cover |= mask
                    holes += 1
            else:
                if cover == every_fold and holes <= 8:
                    return True
    return False


def _cover(pierced):
    """Folds that moved at least one of these layers: unfolding them reveals new holes."""
    cover = 0
    for _, mask in pierced:
        cover |= mask
    return cover


def _norm(points):
    return sorted({(round(x * 32) / 32, round(y * 32) / 32) for x, y in points})


def _layer_map(mask, lines, wrong=None):
    """Map from the folded sheet back to the flat one for a layer moved by the folds in `mask` (as fold_stack
    builds it); `wrong` = (step, line): that fold is unfolded across another crease."""
    t = IDENT
    for i, line in enumerate(lines):
        if mask & 1 << i:
            t = compose(t, reflect_affine(wrong[1] if wrong and wrong[0] == i else line))
    return t


def _same_line(l1, l2):
    return all(abs(a - b) < 1e-9 for a, b in zip(l1, l2)) or all(abs(a + b) < 1e-9 for a, b in zip(l1, l2))


def _distractors(rng, it) -> list | None:
    """Four wrong options, each a typical reasoning error, all clearly different from the answer and from
    one another."""
    correct = it["holes"]
    lines = [st["line"] for st in it["steps"]]
    pierced = [(p, mask) for p, layers, _ in it["_chosen"] for _, mask in layers]
    cands = []
    # 1) only the top layer pierced / every layer pierced, though the punch misses some of them
    cands.append(_norm([apply(layers[-1][0], p) for p, layers, _ in it["_chosen"]]))
    cands.append(_norm([apply(t, p) for p, _, _ in it["_chosen"] for _, t, _ in it["_layers"]]))
    # 2) a fold forgotten when unfolding: the holes of the layers it moved are missing
    for step in range(len(lines)):
        cands.append(_norm([apply(_layer_map(m, lines), p) for p, m in pierced if not m & 1 << step]))
    # 3) a fold unfolded across a wrong crease
    for step, st in enumerate(it["steps"]):
        for _, line in candidate_folds(st["before"]):
            if not _same_line(line, st["line"]):
                cands.append(_norm([apply(_layer_map(m, lines, (step, line)), p) for p, m in pierced]))
    # 4) the whole pattern mirrored or turned
    for f in (lambda x, y: (1 - x, y), lambda x, y: (x, 1 - y), lambda x, y: (y, x), lambda x, y: (1 - y, 1 - x),
              lambda x, y: (1 - y, x), lambda x, y: (y, 1 - x)):
        cands.append(_norm([f(x, y) for x, y in correct]))
    ok = []
    for c in cands:
        if c and c not in ok and _fits(c) and distinct(c, correct):
            ok.append(c)
    rng.shuffle(ok)
    ok.sort(key=lambda c: len(c) != len(correct))     # same number of holes first: counting must not solve it
    pick = []
    for c in ok:
        if all(distinct(c, o) for o in pick):
            pick.append(c)
            if len(pick) == 4:
                return pick
    return None


def _fits(points):
    """Holes as a real punch could leave them: inside the sheet, apart from each other."""
    return all(CLEAR <= v <= 1 - CLEAR for p in points for v in p) and _spaced(points)


def distinct(a, b) -> bool:
    """Two hole patterns that a glance tells apart: one is not a slightly shifted copy of the other
    (some hole is MIN_SHIFT away from every hole of the other), and they differ in at least 40 % of the
    holes (in a pattern of 6–8 holes, one hole off is a spot-the-difference task, not visualization)."""
    far_a = sum(1 for p in a if min(math.dist(p, q) for q in b) > SAME)
    far_b = sum(1 for q in b if min(math.dist(p, q) for p in a) > SAME)
    hausdorff = max(max(min(math.dist(p, q) for q in b) for p in a), max(min(math.dist(p, q) for p in a) for q in b))
    return hausdorff >= MIN_SHIFT and far_a + far_b >= math.ceil(0.4 * max(len(a), len(b)))


def _spaced(points):
    return all(math.dist(p, q) > 3.2 * HOLE_R for i, p in enumerate(points) for q in points[i + 1:])


def _kind_combos(n):
    import itertools
    combos = set()
    for c in itertools.product(("center", "quarter", "diag"), repeat=n):
        combos.add(tuple(sorted(c)))
    return [list(c) for c in sorted(combos)]      # sorted: the same seed gives the same item in any process


def generate(rng: random.Random, target_b: float | None = None, plan=None, avoid=None) -> dict:
    """An item near the target difficulty. A build may come out easier than planned (another kind of fold
    or a punch through the whole stack), so a miss by more than 0.25 is kept only as a fallback: the
    closest of up to four builds is used."""
    plans = [plan] if plan else _plans_near(target_b)
    best, built = None, 0
    for attempt in range(80):
        b, kinds, partial, punches = plans[min(attempt // 8, len(plans) - 1)] if plan else \
            rng.choice(plans[: 3 + attempt // 10])
        order = kinds[:]
        rng.shuffle(order)
        it = _try_build(rng, len(kinds), partial, punches, kinds_pref=order)
        if not it:
            continue
        b = difficulty(it["kinds"], it["partial"], punches)
        dis = _distractors(rng, it)
        if not dis:
            continue
        options = [it["holes"]] + dis
        rng.shuffle(options)
        item = {
            "steps": [{k: v for k, v in st.items() if k != "line"} | {"line": list(st["line"])} for st in it["steps"]],
            "punch": it["punch"], "options": options, "correct": options.index(it["holes"]),
            "kinds": it["kinds"], "partial": it["partial"], "n_punch": punches,
            "a": A_PARAM, "b": b, "c": C_PARAM,
            "key": f"fold:{len(it['kinds'])}:{'+'.join(sorted(it['kinds']))}:{int(it['partial'])}:{punches}",
        }
        if plan or target_b is None or abs(b - target_b) <= 0.25:
            return item
        if best is None or abs(b - target_b) < abs(best["b"] - target_b):
            best = item
        built += 1
        if built == 4:
            break
    if best:
        return best
    raise RuntimeError("could not build a folding item")


def _plans_near(target_b):
    plans = []
    for n in (1, 2, 3, 4):
        for kinds in _kind_combos(n):
            for partial in (False, True):
                for punches in ((1, 2) if n < 4 else (1,)):
                    if n == 1 and partial and punches == 1:
                        continue      # the punch would miss the flap: the only fold would add no hole
                    plans.append((difficulty(kinds, partial, punches), kinds, partial, punches))
    plans.sort(key=lambda p: abs(p[0] - target_b))
    return plans


def practice(rng: random.Random) -> dict:
    return generate(rng, plan=(difficulty(["center"], False, 1), ["center"], False, 1))


def explain(item: dict) -> str:
    n = len(item["options"][item["correct"]])
    return (f"Дырокол пробивает все слои под собой, и каждый слой даёт своё отверстие — после разворачивания "
            f"их {n}, зеркально относительно линий сгиба.")


# ---------- rendering ----------

def _dashed_poly(d, pts, color, width, dash, gap):
    for i in range(len(pts)):
        (x0, y0), (x1, y1) = pts[i], pts[(i + 1) % len(pts)]
        L = math.hypot(x1 - x0, y1 - y0)
        if L == 0:
            continue
        t = 0.0
        while t < L:
            t2 = min(L, t + dash)
            d.line([(x0 + (x1 - x0) * t / L, y0 + (y1 - y0) * t / L),
                    (x0 + (x1 - x0) * t2 / L, y0 + (y1 - y0) * t2 / L)], fill=color, width=width)
            t = t2 + gap


def _arrow(d, p0, p1, color, width, bend=0.35):
    """Curved arrow from p0 to p1."""
    mx, my = (p0[0] + p1[0]) / 2, (p0[1] + p1[1]) / 2
    dx, dy = p1[0] - p0[0], p1[1] - p0[1]
    cx, cy = mx - dy * bend, my + dx * bend
    pts = []
    for i in range(25):
        t = i / 24
        pts.append(((1 - t) ** 2 * p0[0] + 2 * (1 - t) * t * cx + t * t * p1[0],
                    (1 - t) ** 2 * p0[1] + 2 * (1 - t) * t * cy + t * t * p1[1]))
    d.line(pts[:-2], fill=color, width=width, joint="curve")
    (xa, ya), (xb, yb) = pts[-4], pts[-1]
    ang = math.atan2(yb - ya, xb - xa)
    L = width * 3.6
    head = [(xb, yb), (xb - L * math.cos(ang - 0.45), yb - L * math.sin(ang - 0.45)),
            (xb - L * math.cos(ang + 0.45), yb - L * math.sin(ang + 0.45))]
    d.polygon(head, fill=color)


def _panel(step, px, holes=None):
    """One folding step, zoomed so that the sheet before the fold fills the panel."""
    img, d, S = R.tile(px)
    m = S * 0.13
    k = S - 2 * m
    bx0, by0, bx1, by1 = bbox(step["before"])
    zoom = min(1 / (bx1 - bx0), 1 / (by1 - by0), 2.2)
    cx, cy = (bx0 + bx1) / 2, (by0 + by1) / 2

    def tr(p):
        return (S / 2 + (p[0] - cx) * k * zoom, S / 2 + (p[1] - cy) * k * zoom)

    w = max(3, round(S * 0.012))
    _dashed_poly(d, [tr(p) for p in step["before"]], "#A9AFB8", w, S * 0.03, S * 0.022)
    after = [tr(p) for p in step["after"]]
    d.polygon(after, fill="#FFFFFF")
    d.line(after + [after[0], after[1]], fill=R.INK, width=w, joint="curve")
    flap = [tr(p) for p in step["flap_to"]]
    d.polygon(flap, fill="#E3E7ED")
    d.line(flap + [flap[0], flap[1]], fill=R.INK, width=w, joint="curve")
    a0 = tr(centroid(step["flap_from"]))
    a1 = tr(centroid(step["flap_to"]))
    a0 = (a0[0] + (a1[0] - a0[0]) * 0.1, a0[1] + (a1[1] - a0[1]) * 0.1)
    a1 = (a1[0] - (a1[0] - a0[0]) * 0.15, a1[1] - (a1[1] - a0[1]) * 0.15)
    _arrow(d, a0, a1, R.ACCENT, max(4, round(S * 0.02)))
    if holes:
        r = HOLE_R * k * zoom
        for p in holes:
            x, y = tr(p)
            d.ellipse([x - r, y - r, x + r, y + r], fill=R.INK)
    return R.finish(img, px)


def _sheet(holes, px, border=R.BORDER):
    img, d, S = R.tile(px, border=border, border_w=0.012 if border == R.BORDER else 0.026)
    m = S * 0.14
    k = S - 2 * m
    w = max(3, round(S * 0.012))
    d.rectangle([m, m, m + k, m + k], fill="#FFFFFF", outline=R.INK, width=w)
    r = HOLE_R * k
    for x, y in holes:
        cx, cy = m + x * k, m + y * k
        d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=R.INK)
    return R.finish(img, px)


def render(item: dict, reveal: int | None = None, chosen: int | None = None) -> bytes:
    steps = item["steps"]
    n = len(steps)
    W = 1080
    P = min(300, (W - 80 - 24 * (n - 1)) // n)
    T, TG, LABEL = 188, 20, 54
    top = 40
    H = top + P + 70 + T + LABEL + 10
    img = Image.new("RGB", (W, H), R.BG)
    px0 = (W - (n * P + (n - 1) * 24)) // 2
    for i, st in enumerate(steps):
        holes = item["punch"] if i == n - 1 else None
        img.paste(_panel(st, P, holes), (px0 + i * (P + 24), top))
    d = ImageDraw.Draw(img)
    oy = top + P + 70
    ox = (W - (5 * T + 4 * TG)) // 2
    d.line([(ox, oy - 36), (W - ox, oy - 36)], fill=R.BORDER, width=2)
    f = R.font(34, "semibold")
    for i, holes in enumerate(item["options"]):
        x = ox + i * (T + TG)
        border = R.BORDER
        if reveal is not None and i == reveal:
            border = R.GOOD
        elif chosen is not None and i == chosen:
            border = R.BAD
        img.paste(_sheet(holes, T, border), (x, oy))
        color = R.GOOD if reveal is not None and i == reveal else R.MUTED
        R.draw_centered(d, x + T / 2, oy + T + LABEL / 2 - 2, str(i + 1), f, fill=color)
    return R.png(img)
