"""Norms: g-loadings of the domains, age corrections and verbal labels.

Item difficulties are calibrated on a young-adult reference group (about 20–30 years).
Fluid abilities peak in the 20s and decline afterwards; vocabulary grows until about 60
(Salthouse 2009: from 18 to 60 years about -1 SD for spatial visualization, -0.6…-0.7 SD for
reasoning; after 60 the decline speeds up to -0.04…-0.05 SD per year). Teenagers are still developing.
AGE_CURVES give the mean of each age group on the reference scale (SD units); a person is compared
with their own age group, as in every deviation-IQ test. Values are approximations from published
cross-sectional data and should be refined with the bot's own data.
"""

import bisect

# g-loadings of the latent domain abilities (WAIS-IV subtests: Canivez & Watkins 2010, total sample:
# Arithmetic .74, Vocabulary .70, Digit Span .68, Matrix Reasoning .66, Block Design .66, Figure Weights .71;
# divided by the square root of subtest reliability ≈ latent loadings)
LOADINGS = {
    "matrices": 0.75,
    "series": 0.76,
    "verbal": 0.72,
    "folding": 0.66,
    "digits": 0.62,
}

AGE_CURVES = {
    "matrices": [(10, -1.60), (12, -1.15), (14, -0.70), (16, -0.35), (18, -0.12), (20, -0.03), (25, 0.0),
                 (30, -0.05), (40, -0.22), (50, -0.42), (60, -0.65), (70, -1.07), (80, -1.49), (90, -1.91)],
    "series":   [(10, -1.70), (12, -1.25), (14, -0.80), (16, -0.40), (18, -0.15), (20, -0.05), (25, 0.0),
                 (30, -0.03), (40, -0.15), (50, -0.32), (60, -0.55), (70, -0.92), (80, -1.32), (90, -1.72)],
    "verbal":   [(10, -2.00), (12, -1.60), (14, -1.15), (16, -0.75), (18, -0.45), (20, -0.25), (25, 0.0),
                 (30, 0.10), (40, 0.30), (50, 0.45), (60, 0.50), (70, 0.40), (80, 0.15), (90, -0.20)],
    "folding":  [(10, -1.50), (12, -1.10), (14, -0.70), (16, -0.35), (18, -0.12), (20, -0.03), (25, 0.0),
                 (30, -0.08), (40, -0.35), (50, -0.62), (60, -0.90), (70, -1.30), (80, -1.72), (90, -2.15)],
    "digits":   [(10, -1.30), (12, -0.95), (14, -0.60), (16, -0.30), (18, -0.12), (20, -0.04), (25, 0.0),
                 (30, -0.03), (40, -0.12), (50, -0.25), (60, -0.40), (70, -0.60), (80, -0.85), (90, -1.10)],
}

MIN_AGE, MAX_AGE = 10, 99


def age_offset(domain: str, age: float | None) -> float:
    """Mean ability of the age group on the reference scale (linear interpolation)."""
    if age is None:
        return 0.0
    pts = AGE_CURVES[domain]
    ages = [a for a, _ in pts]
    age = min(max(age, ages[0]), ages[-1])
    i = bisect.bisect_right(ages, age)
    if i >= len(pts):
        return pts[-1][1]
    (a0, v0), (a1, v1) = pts[i - 1], pts[i]
    return v0 + (v1 - v0) * (age - a0) / (a1 - a0)


def offsets(age: float | None) -> dict:
    return {k: age_offset(k, age) for k in LOADINGS}


# Wechsler-style descriptive classification
LEVELS = [
    (130, "очень высокий"),
    (120, "высокий"),
    (110, "выше среднего"),
    (90, "средний"),
    (80, "ниже среднего"),
    (70, "низкий"),
    (0, "очень низкий"),
]


def level(iq: float) -> str:
    for threshold, name in LEVELS:
        if iq >= threshold:
            return name
    return LEVELS[-1][1]
