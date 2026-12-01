#!/usr/bin/env python3
"""Monte Carlo check of the adaptive test: simulated people answer generated items according to the model;
how close is the estimated IQ to the true one, and are the 90 % intervals honest?

Usage: .venv/bin/python simulate.py [n_people] [mode]
This checks the measurement machinery (CAT, scoring, intervals) under the model's own assumptions —
not the validity of the item parameters, which needs real data.
"""

import math
import random
import statistics
import sys
import time

import irt
import norms
from engine import DOMAINS, block_done, current, estimate, finished, make_item, new_state, next_block, record


def simulate_person(rng: random.Random, mode: str, age: int):
    lam = norms.LOADINGS
    g = rng.gauss(0, 1)
    theta = {k: lam[k] * g + math.sqrt(1 - lam[k] ** 2) * rng.gauss(0, 1) for k in lam}
    state = new_state(mode, age, rng.randrange(10 ** 9))
    while not finished(state):
        dom, _ = current(state)
        while not block_done(state):
            item = make_item(state, dom)
            raw = norms.age_offset(dom, age) + theta[dom]
            p = float(irt.p_correct(raw, item["a"], item["b"], item["c"]))
            record(state, dom, item, rng.random() < p)
        next_block(state)
    est = estimate(state)
    true_c = sum(theta.values()) / irt.composite_sd(lam)
    return est, theta, true_c


def main():
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 300
    mode = sys.argv[2] if len(sys.argv) > 2 else "full"
    rng = random.Random(12345)
    t0 = time.time()
    rows = []
    for i in range(n):
        age = rng.choice([18, 25, 35, 45, 60, 72])
        est, theta, true_c = simulate_person(rng, mode, age)
        rows.append((est, theta, true_c))
    dt = time.time() - t0
    true_iq = [100 + 15 * t for _, _, t in rows]
    est_iq = [e["iq"] for e, _, _ in rows]
    r = statistics.correlation(true_iq, est_iq)
    rmse = math.sqrt(statistics.mean((a - b) ** 2 for a, b in zip(true_iq, est_iq)))
    cover = statistics.mean(1 if e["lo"] <= t <= e["hi"] else 0 for (e, _, _), t in zip(rows, true_iq))
    half = statistics.mean((e["hi"] - e["lo"]) / 2 for e, _, _ in rows)
    print(f"mode={mode} n={n}  {dt / n:.2f} s/person")
    print(f"full-scale IQ: r(true, est)={r:.3f}  reliability≈{r * r:.3f}  RMSE={rmse:.1f}  "
          f"90% CI ±{half:.1f}  coverage={cover:.1%}  SD(est)={statistics.pstdev(est_iq):.1f}")
    for lo, hi in ((-99, 70), (70, 85), (85, 115), (115, 130), (130, 999)):
        sel = [(t, e) for t, e in zip(true_iq, est_iq) if lo <= t < hi]
        if sel:
            bias = statistics.mean(e - t for t, e in sel)
            print(f"  true {lo:>4}–{hi:<4} n={len(sel):4d}  bias={bias:+.1f}")
    for d in DOMAINS:
        pairs = [(th[d], e["domains"][d]["iq"]) for e, th, _ in rows if d in e["domains"]]
        if pairs:
            rd = statistics.correlation([p[0] for p in pairs], [p[1] for p in pairs])
            hd = statistics.mean(e["domains"][d]["half"] for e, _, _ in rows if d in e["domains"])
            print(f"  {d:9s} r={rd:.3f} rel≈{rd * rd:.2f}  90% CI ±{hd:.1f}")


if __name__ == "__main__":
    main()
