#!/usr/bin/env python3
"""Report: how well do the difficulty priors match real answers?

For every item family (matrix rule set, series family, verbal item, folding plan, digit-span length) it
compares observed accuracy with the accuracy the model expects for the people who saw it (their final
domain estimate), and suggests a shift of b that would remove the gap. Nothing is changed automatically:
a shift should be applied to the generator's cost tables only with enough answers (n ≥ 50 per family).

Usage: .venv/bin/python calibrate.py [min_n]
"""

import json
import sys
from collections import defaultdict

import db
import irt
import norms


def main():
    min_n = int(sys.argv[1]) if len(sys.argv) > 1 else 20
    c = db.conn()
    people = {}
    for row in c.execute("SELECT id, age, result FROM attempts WHERE status='done'"):
        res = json.loads(row["result"])
        people[row["id"]] = {d: norms.age_offset(d, row["age"]) + (v["iq"] - 100) / 15
                             for d, v in res["domains"].items()}
    groups = defaultdict(list)
    for r in c.execute("SELECT attempt_id, domain, item_key, correct, a, b, c FROM responses WHERE practice=0"):
        th = people.get(r["attempt_id"], {}).get(r["domain"])
        if th is None or r["correct"] is None:
            continue
        groups[(r["domain"], r["item_key"])].append((th, r["a"], r["b"], r["c"], r["correct"]))
    print(f"{'domain':9s} {'item family':48s} {'n':>5s} {'obs':>5s} {'exp':>5s} {'Δb':>6s}")
    for (dom, key), rows in sorted(groups.items()):
        if len(rows) < min_n:
            continue
        obs = sum(r[4] for r in rows) / len(rows)
        exp = sum(float(irt.p_correct(th, a, b, cc)) for th, a, b, cc, _ in rows) / len(rows)
        # Newton steps for the shift δ that makes expected = observed
        delta = 0.0
        for _ in range(20):
            ps = [float(irt.p_correct(th, a, b + delta, cc)) for th, a, b, cc, _ in rows]
            f = sum(ps) - sum(r[4] for r in rows)
            deriv = -sum(a * (p - cc) * (1 - p) / (1 - cc) for (th, a, b, cc, _), p in zip(rows, ps))
            if abs(deriv) < 1e-9:
                break
            delta = max(-3.0, min(3.0, delta - f / deriv))
        print(f"{dom:9s} {key[:48]:48s} {len(rows):5d} {obs:5.2f} {exp:5.2f} {delta:+6.2f}")


if __name__ == "__main__":
    main()
