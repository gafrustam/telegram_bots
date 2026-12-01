"""Backward digit span (working memory, Gwm), as in the WAIS Digit Span Backward.

Digits appear one at a time (one per second); the person types them in reverse order.
Each trial is an IRT item whose difficulty depends on the length: b = 0.75·(L − 5.3) on the young-adult
scale (about 5 digits backward for an average young adult, SD ≈ 1.3 digits).
"""

import random

A_PARAM = 1.8
C_PARAM = 0.0
L_MID = 5.3
B_PER_DIGIT = 0.75
MIN_LEN, MAX_LEN = 2, 9
SHOW_SECONDS = 1.0
EMOJI = {str(i): f"{i}️⃣" for i in range(10)}


def b_of(length: int) -> float:
    return round(B_PER_DIGIT * (length - L_MID), 2)


def length_for(theta_raw: float) -> int:
    return max(MIN_LEN, min(MAX_LEN, round(L_MID + theta_raw / B_PER_DIGIT)))


def response_limit(length: int) -> int:
    return 15 + 3 * length


def sequence(rng: random.Random, length: int) -> str:
    """Digits 1–9 without repeats and without runs like 3-4-5 or 7-6-5 (too easy to chunk)."""
    while True:
        d = [int(x) for x in rng.sample("123456789", length)]
        if not any(d[i + 1] - d[i] == d[i + 2] - d[i + 1] and abs(d[i + 1] - d[i]) == 1 for i in range(length - 2)):
            return "".join(map(str, d))


def generate(rng: random.Random, target_b: float | None = None, length: int | None = None, avoid=None) -> dict:
    if length is None:
        length = max(MIN_LEN, min(MAX_LEN, round(L_MID + target_b / B_PER_DIGIT)))
    seq = sequence(rng, length)
    return {"seq": seq, "answer": seq[::-1], "length": length, "key": f"span{length}",
            "a": A_PARAM, "b": b_of(length), "c": C_PARAM}


def practice(rng: random.Random) -> dict:
    return generate(rng, length=3)


def check(item: dict, text: str) -> tuple[bool, str | None]:
    digits = "".join(ch for ch in (text or "") if ch.isdigit())
    if not digits:
        return False, None
    return digits == item["answer"], digits


def explain(item: dict) -> str:
    return f"Было {' '.join(item['seq'])} — наоборот: {' '.join(item['answer'])}."
