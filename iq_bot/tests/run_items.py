"""Item quality: paper folding (every fold adds holes, options a glance tells apart, the key is right) and
digit span (no digit twice, the display marks each new digit). Run: ../.venv/bin/python run_items.py
"""
import asyncio, random, time
from fake import *          # B (bot), bot (FakeBot), upd_cb, current, wait_phase, db, USER, digits
from items import folding as F


def holes_per_unfold(item):
    """Visible holes while unfolding: folded, after undoing the last fold, ..., the flat sheet."""
    lines = [tuple(st["line"]) for st in item["steps"]]
    layers = [(F.SQUARE, F.IDENT, 0)]
    for i, line in enumerate(lines):
        layers = F.fold_stack(layers, line, i)
    pierced = [(tuple(p), m) for p in item["punch"] for poly, _, m in layers
               if F.inside_clear(poly, tuple(p), F.CLEAR) == 1]
    counts, flat = [], None
    for first in range(len(lines), -1, -1):          # folds `first`.. are undone
        spots = set()
        for p, m in pierced:
            t = F.IDENT
            for j in range(first, len(lines)):
                if m & 1 << j:
                    t = F.compose(t, F.reflect_affine(lines[j]))
            q = F.apply(t, p)
            spots.add((round(q[0], 6), round(q[1], 6)))
            if first == 0:
                flat = (flat or []) + [q]
        counts.append(len(spots))
    return counts, F._norm(flat)


def test_folding(n=300):
    rng = random.Random(2026)
    slow = 0.0
    for k in range(n):
        target = rng.uniform(-2.0, 1.6)
        t0 = time.perf_counter()
        it = F.generate(random.Random(rng.randrange(10 ** 9)), target)
        slow = max(slow, time.perf_counter() - t0)
        counts, flat = holes_per_unfold(it)
        assert all(b > a for a, b in zip(counts, counts[1:])), f"a fold adds no holes: {counts}"
        assert flat == it["options"][it["correct"]], "the answer key does not match the geometry"
        opts = it["options"]
        assert len(opts) == 5 and len({tuple(o) for o in opts}) == 5
        for i in range(5):
            assert F._fits(opts[i]), f"option {i} is not a possible sheet: {opts[i]}"
            for j in range(i + 1, 5):
                assert F.distinct(opts[i], opts[j]), f"look-alike options {i + 1} and {j + 1}: {opts[i]} {opts[j]}"
    practice = F.practice(random.Random(1))
    assert holes_per_unfold(practice)[0] == [1, 2]
    print(f"  ok  folding: {n} items — every fold adds holes, key right, options distinct; slowest {slow:.2f} s")


def test_digit_sequences():
    rng = random.Random(7)
    for _ in range(3000):
        length = rng.randint(digits.MIN_LEN, digits.MAX_LEN)
        seq = digits.sequence(rng, length)
        assert len(seq) == length and len(set(seq)) == length, seq          # no digit twice at all
        assert all(a != b for a, b in zip(seq, seq[1:])), seq               # so never twice in a row
        d = [int(c) for c in seq]
        assert not any(d[i + 1] - d[i] == d[i + 2] - d[i + 1] and abs(d[i + 1] - d[i]) == 1
                       for i in range(length - 2)), seq
    print("  ok  digit sequences: no repeated digit, no 3-4-5 runs")


async def test_digit_display():
    """Each digit comes with one more dot under it; after the digits — the prompt without dots."""
    shown = []
    orig = bot.edit_message_text

    async def spy(text, chat_id, message_id, parse_mode=None, reply_markup=None):
        dots = reply_markup.inline_keyboard[0][0].text if reply_markup and \
            reply_markup.inline_keyboard[0][0].callback_data == "dots" else None
        shown.append((text, dots))
        return await orig(text, chat_id, message_id, parse_mode=parse_mode, reply_markup=reply_markup)

    await B.cmd_start(upd_text("/start"), ctx)
    await B.on_button(upd_cb("m:express"), ctx)
    await B.on_text(upd_text("30"), ctx)
    att, st = current(); aid = att["id"]
    st["block"] = 4; st["phase"] = "between"; st["ui"] += 1; db.save_state(aid, st)
    await B.on_button(upd_cb(f"c:{aid}:{st['ui']}"), ctx)
    att, st = current(); assert st["item"]["domain"] == "digits"
    bot.edit_message_text = spy
    await B.on_button(upd_cb(f"sp:{aid}:{st['ui']}"), ctx)
    att, st = await wait_phase(["span_input"])
    del bot.edit_message_text
    seq = st["item"]["seq"]
    digit_frames = [(t, d) for t, d in shown if t in digits.EMOJI.values()]
    assert [t for t, _ in digit_frames] == [digits.EMOJI[c] for c in seq], digit_frames
    assert [d for _, d in digit_frames] == [" ".join("●" * k) for k in range(1, len(seq) + 1)], digit_frames
    assert shown[-1][1] is None and "✍️" in shown[-1][0], shown[-1]
    await B.on_button(upd_cb("dots"), ctx)          # tapping the dots does nothing
    assert current()[1]["ui"] == st["ui"]
    print(f"  ok  digit display: {' '.join(seq)} shown with 1..{len(seq)} dots, then the prompt")


async def main():
    test_folding()
    test_digit_sequences()
    await test_digit_display()
    print("ALL ITEM CHECKS OK")
    for t in asyncio.all_tasks():
        if t is not asyncio.current_task():
            t.cancel()

asyncio.run(main())
