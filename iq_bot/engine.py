"""Test logic independent of Telegram: plan, adaptive item selection (CAT), scoring.

State of an attempt is a JSON-serializable dict (stored in the DB), so a test survives bot restarts.
"""

import math
import random

import irt
import norms
from items import digits, folding, matrices, series, verbal

DOMAINS = {
    "matrices": {"module": matrices, "block": "Матрицы", "ability": "Логика", "emoji": "🧩", "input": "choice"},
    "series": {"module": series, "block": "Числовые ряды", "ability": "Числа", "emoji": "🔢", "input": "typed"},
    "verbal": {"module": verbal, "block": "Слова", "ability": "Речь", "emoji": "📖", "input": "choice"},
    "folding": {"module": folding, "block": "Сгибание листа", "ability": "Пространство", "emoji": "📐",
                "input": "choice"},
    "digits": {"module": digits, "block": "Цифры наоборот", "ability": "Память", "emoji": "🧠", "input": "span"},
}

# Lengths chosen by simulation (simulate.py): the full test ≈ ±7 IQ points (90 % interval), the short one ≈ ±10.
# The short test samples all five domains: a few items in every domain beat many items in three.
MODES = {
    "full": [("matrices", 12), ("series", 12), ("verbal", 16), ("folding", 10), ("digits", 12)],
    "express": [("matrices", 5), ("series", 5), ("verbal", 8), ("folding", 4), ("digits", 6)],
}
# rough minutes per block, for the UI
BLOCK_MINUTES = {"matrices": 0.8, "series": 0.6, "verbal": 0.25, "folding": 0.6, "digits": 0.3}

START_EASIER = 0.7      # the first item of a block is easier than the current estimate: a gentle start
JITTER = 0.2            # randomness of the target difficulty (exposure control, variety)


def new_state(mode: str, age: int, seed: int, seen_verbal: list[str] | None = None) -> dict:
    return {"mode": mode, "age": age, "seed": seed, "block": 0, "n": {}, "resp": {}, "keys": {},
            "seen_verbal": list(seen_verbal or [])[-300:], "seq": 0}


def plan(state: dict) -> list[tuple[str, int]]:
    return MODES[state["mode"]]


def current(state: dict) -> tuple[str, int] | None:
    p = plan(state)
    return p[state["block"]] if state["block"] < len(p) else None


def responses(state: dict) -> dict:
    return {k: [tuple(r) for r in v] for k, v in state["resp"].items()}


def posterior(state: dict) -> dict:
    return irt.posterior(responses(state), norms.LOADINGS, norms.offsets(state["age"]))


def theta_raw(state: dict, domain: str, post: dict | None = None) -> float:
    post = post or posterior(state)
    return norms.age_offset(domain, state["age"]) + post["domains"][domain][0]


def rng_for(state: dict) -> random.Random:
    state["seq"] += 1
    return random.Random(state["seed"] * 1_000_003 + state["seq"])


def make_item(state: dict, domain: str) -> dict:
    """Next adaptive item of a block: the most informative difficulty for the current estimate."""
    mod = DOMAINS[domain]["module"]
    rng = rng_for(state)
    th = theta_raw(state, domain)
    a, c = mod.A_PARAM, getattr(mod, "C_PARAM", 1 / 8)
    target = irt.best_difficulty(th, a, c) + rng.gauss(0, JITTER)
    if state["n"].get(domain, 0) == 0:
        target -= START_EASIER
    avoid = set(state["keys"].get(domain, []))
    if domain == "verbal":
        avoid |= set(state["seen_verbal"])
        item = verbal.generate(rng, target, avoid=avoid, last_type=state.get("last_verbal_type"))
        state["last_verbal_type"] = item["type"]
    else:
        item = mod.generate(rng, target, avoid=avoid)
    item["domain"] = domain
    item["target"] = round(target, 2)
    if domain == "matrices":
        item = matrices.to_json(item)
    return item


def make_practice(state: dict, domain: str) -> dict:
    mod = DOMAINS[domain]["module"]
    item = mod.practice(rng_for(state))
    item["domain"] = domain
    if domain == "matrices":
        item = matrices.to_json(item)
    return item


def record(state: dict, domain: str, item: dict, correct: bool) -> None:
    state["resp"].setdefault(domain, []).append([item["a"], item["b"], item["c"], int(correct)])
    state["keys"].setdefault(domain, []).append(item.get("key") or item.get("id"))
    state["n"][domain] = state["n"].get(domain, 0) + 1
    if domain == "verbal":
        state["seen_verbal"].append(item["id"])


def block_done(state: dict) -> bool:
    cur = current(state)
    return cur is None or state["n"].get(cur[0], 0) >= cur[1]


def next_block(state: dict) -> None:
    state["block"] += 1


def finished(state: dict) -> bool:
    return current(state) is None


def remaining_minutes(state: dict) -> int:
    p = plan(state)
    total = 0.0
    for i in range(state["block"], len(p)):
        dom, n = p[i]
        left = n - state["n"].get(dom, 0)
        total += left * BLOCK_MINUTES[dom]
    return max(1, round(total))


def estimate(state: dict) -> dict:
    """Full-scale IQ (age-normed) with a 90 % interval, and an index for each domain that was tested."""
    post = posterior(state)
    z, sd = post["composite"]
    iq = irt.to_iq(z)
    half = 1.645 * 15 * sd
    tested = [d for d, _ in plan(state) if state["resp"].get(d)]
    domains = {}
    for d in tested:
        m, s = post["domains"][d]
        domains[d] = {"iq": irt.to_iq(m), "half": 1.645 * 15 * s, "n": len(state["resp"][d]),
                      "correct": sum(r[3] for r in state["resp"][d])}
    return {
        "iq": iq, "lo": iq - half, "hi": iq + half, "se": 15 * sd, "percentile": irt.percentile(z),
        "level": norms.level(iq), "domains": domains, "g": post["g"],
        "complete": all(state["n"].get(d, 0) >= n for d, n in plan(state)),
        "tested": tested,
    }


def round_iq(x: float) -> int:
    return int(math.floor(x + 0.5))
