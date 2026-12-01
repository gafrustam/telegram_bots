"""End-to-end flow test with a fake Telegram bot (no network). Run: ../.venv/bin/python run_flow.py"""
import asyncio, json, random, time
from fake import *

async def run(mode, p_correct=0.7):
    rng = random.Random(1)
    await B.cmd_start(upd_text("/start"), ctx)
    menu = bot.msgs[db.get_user(USER.id)["menu_msg"]]
    assert f"m:{mode}" in buttons(menu), buttons(menu)
    await B.on_button(upd_cb(f"m:{mode}"), ctx)
    if USER.id in B.pending_age:
        await B.on_text(upd_text("abc"), ctx)          # invalid age
        await B.on_text(upd_text("34"), ctx)
    att, st = current()
    assert st["phase"] == "rules", st["phase"]
    await B.on_button(upd_cb(f"r:{att['id']}:{st['ui']}"), ctx)
    steps = 0
    while True:
        steps += 1
        assert steps < 400, "too many steps"
        att, st = current()
        if att is None: break
        ph = st["phase"]; aid = att["id"]; ui = st["ui"]
        msg = bot.msgs.get(st["msg_id"])
        item = st.get("item") or {}
        dom = item.get("domain")
        if ph == "intro":
            if dom == "digits":
                await B.on_button(upd_cb(f"sp:{aid}:{ui}"), ctx); await wait_phase(["span_input"])
            elif dom == "series":
                await B.on_text(upd_text(str(item["answer"])), ctx)
            else:
                await B.on_button(upd_cb(f"p:{aid}:{ui}:{(item['correct'] + 1) % 5}"), ctx)   # a wrong practice answer
        elif ph == "span_input":
            ans = item["answer"] if rng.random() < p_correct else "12"
            await B.on_text(upd_text(ans), ctx)
            if st.get("practice"): continue
            await asyncio.sleep(0.01)
            att2, st2 = current()
            if st2 and st2["phase"] == "span_show": await wait_phase(["span_input", "between"])
        elif ph == "practice_fb":
            bts = buttons(msg); assert any(b.startswith("b:") for b in bts), bts
            await B.on_button(upd_cb(f"b:{aid}:{ui}"), ctx)
            if dom == "digits": await wait_phase(["span_input"])
        elif ph == "item":
            ok = rng.random() < p_correct
            if dom == "series":
                await B.on_text(upd_text("сорок" if steps % 17 == 0 else str(item["answer"] if ok else item["answer"] + 1)), ctx)
                att2, st2 = current()
                if st2["ui"] == ui:   # invalid text: still same item
                    await B.on_text(upd_text(str(item["answer"])), ctx)
            else:
                k = item["correct"] if ok else (item["correct"] + 1) % len(item["options"])
                if steps % 23 == 0:
                    await B.on_button(upd_cb(f"a:{aid}:{ui - 1}:{k}"), ctx)   # stale button
                await B.on_button(upd_cb(f"a:{aid}:{ui}:{k}"), ctx)
        elif ph == "between":
            await B.on_button(upd_cb(f"c:{aid}:{ui}"), ctx)
        elif ph == "span_show":
            await wait_phase(["span_input"])
        else:
            raise AssertionError(f"unexpected phase {ph}")
    done = db.finished_attempts(USER.id, 1)[0]
    res = json.loads(done["result"])
    print(f"{mode}: IQ {res['iq']:.1f} [{res['lo']:.1f}–{res['hi']:.1f}] items={res['items']} complete={res['complete']} steps={steps}")
    print("   domains:", {d: round(v["iq"]) for d, v in res["domains"].items()})
    return res

async def main():
    r1 = await run("express", 0.75)
    # timeout path: start full test, let one item time out via the timer
    r2 = await run("full", 0.6)
    print("photos rendered/sent:", bot.photos, " messages alive:", len(bot.msgs))
    kinds = {}
    for k, _ in bot.log: kinds[k] = kinds.get(k, 0) + 1
    print(kinds)
    print("answers shown:", [x for x in bot.log if x[0] == "answer"][:5])
    for t in asyncio.all_tasks():
        if t is not asyncio.current_task(): t.cancel()

asyncio.run(main())
