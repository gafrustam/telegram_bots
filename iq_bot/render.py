"""Shared drawing helpers: palette, fonts, supersampled tiles, shapes, PNG export."""

import io
import math
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

FONT_PATH = Path(__file__).resolve().parent / "assets" / "fonts" / "Inter.ttf"

# palette
BG = "#F3F4F6"          # canvas
CARD = "#FFFFFF"        # tiles
BORDER = "#DADDE2"
INK = "#1D1D1F"
MUTED = "#7B818B"
ACCENT = "#4263EB"
ACCENT_SOFT = "#E7ECFE"
GOOD = "#2B8A3E"
BAD = "#C92A2A"
FILLS = ["#FFFFFF", "#C9CDD3", "#6E737B", "#1D1D1F"]   # white, light, dark, black

WEIGHTS = {"regular": 400, "medium": 500, "semibold": 600, "bold": 700, "extrabold": 800}

SS = 3  # supersampling factor for shapes


@lru_cache(maxsize=64)
def font(size: int, weight: str = "regular") -> ImageFont.FreeTypeFont:
    f = ImageFont.truetype(str(FONT_PATH), size)
    try:
        f.set_variation_by_axes([min(32, max(14, size * 0.75)), WEIGHTS[weight]])
    except OSError:
        pass
    return f


def text_size(draw: ImageDraw.ImageDraw, text: str, f) -> tuple[int, int]:
    l, t, r, b = draw.textbbox((0, 0), text, font=f)
    return r - l, b - t


def draw_centered(draw, cx, cy, text, f, fill=INK):
    """Text centered on (cx, cy) by its ink box."""
    l, t, r, b = draw.textbbox((0, 0), text, font=f)
    draw.text((cx - (l + r) / 2, cy - (t + b) / 2), text, font=f, fill=fill)


def fit_font(draw, text, max_w, size, weight="semibold", min_size=18):
    while size > min_size:
        f = font(size, weight)
        if text_size(draw, text, f)[0] <= max_w:
            return f
        size -= 2
    return font(min_size, weight)


def tile(size_px: int, bg=BG, card=CARD, border=BORDER, radius=0.06, border_w=0.012):
    """A supersampled square card: returns (image, draw, S) where S is the side in supersampled px."""
    S = size_px * SS
    img = Image.new("RGB", (S, S), bg)
    d = ImageDraw.Draw(img)
    bw = max(2, round(S * border_w))
    d.rounded_rectangle([0, 0, S - 1, S - 1], radius=round(S * radius), fill=card, outline=border, width=bw)
    return img, d, S


def finish(img: Image.Image, size_px: int) -> Image.Image:
    return img.resize((size_px, size_px), Image.LANCZOS)


def png(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()


# ---------- shapes ----------

def _regular(n: int, rot: float = -90.0):
    return [(math.cos(math.radians(rot + 360.0 * i / n)), math.sin(math.radians(rot + 360.0 * i / n)))
            for i in range(n)]


UNIT_SHAPES = {
    "triangle": _regular(3),
    "square": _regular(4, -45.0),
    "pentagon": _regular(5),
    "hexagon": _regular(6, 0.0),
    "diamond": [(0, -1), (0.72, 0), (0, 1), (-0.72, 0)],
    "pointer": [(0, -1), (0.55, 1), (0, 0.62), (-0.55, 1)],   # arrow-head: orientation is obvious
}
SIDES_SHAPE = {3: "triangle", 4: "square", 5: "pentagon", 6: "hexagon"}
# visual size compensation: a circle looks bigger than a triangle of the same box
SHAPE_SCALE = {"circle": 0.90, "triangle": 1.0, "square": 0.86, "pentagon": 0.96, "hexagon": 0.95,
               "diamond": 1.0, "pointer": 1.0}


def shape_points(name: str, cx: float, cy: float, d: float, angle_deg: float = 0.0):
    """Polygon of a shape fitted into a d×d box centered on (cx, cy), rotated by angle_deg clockwise."""
    pts = UNIT_SHAPES[name]
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    bx, by = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
    span = max(max(xs) - min(xs), max(ys) - min(ys))
    k = d * SHAPE_SCALE[name] / span
    a = math.radians(angle_deg)
    ca, sa = math.cos(a), math.sin(a)
    out = []
    for x, y in pts:
        x, y = (x - bx) * k, (y - by) * k
        out.append((cx + x * ca - y * sa, cy + x * sa + y * ca))
    return out


def draw_shape(d: ImageDraw.ImageDraw, name: str, cx, cy, size, fill="#FFFFFF", outline=INK, width=6,
               angle=0.0):
    if name == "circle":
        r = size * SHAPE_SCALE["circle"] / 2
        d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=fill, outline=outline, width=width)
        return
    pts = shape_points(name, cx, cy, size, angle)
    d.polygon(pts, fill=fill)
    # PIL's polygon outline is 1px: draw the outline as a closed thick line with round joints
    d.line(pts + [pts[0], pts[1]], fill=outline, width=width, joint="curve")


# ---------- result card ----------

def _rgba(hex_color: str, alpha: float) -> tuple:
    h = hex_color.lstrip("#")
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), round(255 * alpha))


def result_card(iq: int, lo: int, hi: int, percentile: float, level: str, rows: list[tuple[str, int, int, int]],
                footer: str) -> bytes:
    """Hero IQ, the bell curve with the person's position and 90 % band, and the ability profile.
    rows: (name, index, lo, hi)."""
    W = 1080
    H = 830 + 92 * len(rows) + 130 if rows else 820
    S = SS
    img = Image.new("RGB", (W * S, H * S), CARD)
    over = Image.new("RGBA", (W * S, H * S), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    o = ImageDraw.Draw(over)

    # hero
    d.text((72 * S, 64 * S), "IQ", font=font(40 * S, "semibold"), fill=MUTED)
    hero = font(196 * S, "bold")
    d.text((64 * S, 92 * S), str(iq), font=hero, fill=INK)
    hw = text_size(d, str(iq), hero)[0]
    x2 = 64 * S + hw + 44 * S
    d.text((x2, 148 * S), level.capitalize(), font=font(48 * S, "semibold"), fill=INK)
    top_share = 100 - percentile
    share = (f"выше, чем у {percentile:.0f}% ровесников" if percentile >= 50
             else f"у {top_share:.0f}% ровесников результат выше")
    d.text((x2, 214 * S), share, font=font(34 * S, "regular"), fill=MUTED)
    d.text((x2, 260 * S), f"90%-й интервал: {lo}–{hi}", font=font(34 * S, "regular"), fill=MUTED)

    # bell curve, IQ 55–145
    x0, x1 = 72 * S, (W - 72) * S
    base = 640 * S
    peak = 250 * S

    def X(v):
        return x0 + (min(max(v, 55), 145) - 55) / 90 * (x1 - x0)

    def Y(v):
        z = (v - 100) / 15
        return base - peak * math.exp(-0.5 * z * z)

    curve = [(X(v / 4), Y(v / 4)) for v in range(55 * 4, 145 * 4 + 1)]
    o.polygon([(x0, base)] + curve + [(x1, base)], fill=_rgba(ACCENT, 0.10))
    band = [(X(v / 4), Y(v / 4)) for v in range(max(55, lo) * 4, min(145, hi) * 4 + 1)]
    if len(band) > 1:
        o.polygon([(band[0][0], base)] + band + [(band[-1][0], base)], fill=_rgba(ACCENT, 0.22))
    img.paste(over, (0, 0), over)
    over = Image.new("RGBA", (W * S, H * S), (0, 0, 0, 0))
    o = ImageDraw.Draw(over)
    d.line(curve, fill=ACCENT, width=5 * S, joint="curve")
    d.line([(x0, base), (x1, base)], fill=BORDER, width=2 * S)
    tick = font(30 * S, "regular")
    for v in (70, 85, 100, 115, 130, 145):
        d.line([(X(v), base), (X(v), base + 12 * S)], fill=BORDER, width=2 * S)
        draw_centered(d, X(v), base + 38 * S, str(v), tick, fill=MUTED)
    mx, my = X(iq), Y(iq)
    d.line([(mx, my), (mx, base)], fill=INK, width=4 * S)
    r = 15 * S
    d.ellipse([mx - r - 5 * S, my - r - 5 * S, mx + r + 5 * S, my + r + 5 * S], fill=CARD)
    d.ellipse([mx - r, my - r, mx + r, my + r], fill=INK)

    # profile: dot + 90 % whisker per ability, reference line at 100
    if rows:
        d.text((72 * S, 760 * S), "Профиль способностей", font=font(36 * S, "semibold"), fill=INK)
        lx0, lx1 = 380 * S, 900 * S

        def PX(v):
            return lx0 + (min(max(v, 55), 145) - 55) / 90 * (lx1 - lx0)

        row_h = 92 * S
        y_top = 830 * S
        y_end = y_top + row_h * len(rows)
        d.line([(PX(100), y_top - 10 * S), (PX(100), y_end - 30 * S)], fill=BORDER, width=2 * S)
        for v in (70, 85, 115, 130):
            d.line([(PX(v), y_top - 10 * S), (PX(v), y_end - 30 * S)], fill="#EEF0F3", width=2 * S)
        name_f, val_f = font(34 * S, "medium"), font(36 * S, "semibold")
        for i, (name, val, rlo, rhi) in enumerate(rows):
            cy = y_top + i * row_h + 30 * S
            d.text((72 * S, cy - 22 * S), name, font=name_f, fill=INK)
            o.line([(PX(rlo), cy), (PX(rhi), cy)], fill=_rgba(ACCENT, 0.35), width=12 * S)
            img.paste(over, (0, 0), over)
            over = Image.new("RGBA", (W * S, H * S), (0, 0, 0, 0))
            o = ImageDraw.Draw(over)
            rr = 13 * S
            px = PX(val)
            d.ellipse([px - rr - 5 * S, cy - rr - 5 * S, px + rr + 5 * S, cy + rr + 5 * S], fill=CARD)
            d.ellipse([px - rr, cy - rr, px + rr, cy + rr], fill=ACCENT)
            d.text((940 * S, cy - 24 * S), str(val), font=val_f, fill=INK)
        for v in (70, 100, 130):
            draw_centered(d, PX(v), y_end - 4 * S, str(v), font(26 * S, "regular"), fill=MUTED)
    draw_centered(d, W * S / 2, (H - 38) * S, footer, font(28 * S, "regular"), fill=MUTED)
    return png(img.resize((W, H), Image.LANCZOS))
