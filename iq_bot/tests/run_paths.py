"""Timeouts, resume, restart recovery, early finish, history. Run: ../.venv/bin/python run_paths.py"""
import asyncio, json, time
from fake import *          # FakeBot, upd_cb, upd_text, current, buttons, wait_phase, B, db, bot, ctx, USER

async def main():
    # --- start a short test, accept rules, practice, first item
    await B.cmd_start(upd_text("/start"), ctx)
    await B.on_button(upd_cb("m:express"), ctx)
    await B.on_text(upd_text("29"), ctx)
    att, st = current(); aid = att["id"]
    await B.on_button(upd_cb(f"r:{aid}:{st['ui']}"), ctx)
    att, st = current()
    await B.on_button(upd_cb(f"p:{aid}:{st['ui']}:{st['item']['correct']}"), ctx)   # correct practice
    att, st = current(); assert st["phase"] == "practice_fb"
    cap = bot.msgs[st["msg_id"]].caption; print("practice feedback:", cap.replace("\n", " | ")[:160])
    await B.on_button(upd_cb(f"b:{aid}:{st['ui']}"), ctx)
    att, st = current(); assert st["phase"] == "item"
    print("item caption:", bot.msgs[st["msg_id"]].caption)

    # --- timeout: shrink the deadline and re-arm the timer
    st["deadline"] = time.time() + 0.3; st["limit"] = 120
    db.save_state(aid, st); B.arm_timer(bot, USER.id, aid, st)
    await wait_phase(["timeout"], timeout=6)
    att, st = current()
    print("timeout caption:", bot.msgs[st["msg_id"]].caption.replace("\n", " | "))
    r = db.conn().execute("SELECT correct, timed_out FROM responses WHERE attempt_id=? ORDER BY id DESC LIMIT 1", (aid,)).fetchone()
    assert r["correct"] == 0 and r["timed_out"] == 1
    await B.on_button(upd_cb(f"n:{aid}:{st['ui']}"), ctx)
    att, st = current(); assert st["phase"] == "item"

    # --- /start during the test -> resume screen -> continue (same item, new message)
    item_before = st["item"]["key"]; old_msg = st["msg_id"]
    await B.cmd_start(upd_text("/start"), ctx)
    menu = bot.msgs[db.get_user(USER.id)["menu_msg"]]
    print("resume screen:", menu.text.replace("\n", " | "), buttons(menu))
    await B.on_button(upd_cb(f"z:{aid}"), ctx)
    att, st = current()
    assert st["phase"] == "item" and st["item"]["key"] == item_before and st["msg_id"] != old_msg and old_msg not in bot.msgs

    # --- restart recovery: deadline passed while the bot was down -> paused, item not counted
    n_before = sum(st["n"].values())
    st["deadline"] = time.time() - 30; db.save_state(aid, st)
    B.cancel_timer(aid)
    app = SimpleNamespace(bot=bot)
    async def noop(*a, **k): pass
    bot.set_my_commands = noop; bot.set_my_short_description = noop; bot.set_my_description = noop
    await B.on_startup(app)
    att, st = current(); assert st["phase"] == "paused" and sum(st["n"].values()) == n_before
    print("after restart:", bot.msgs[st["msg_id"]].text.replace("\n", " | "))
    await B.on_button(upd_cb(f"n:{aid}:{st['ui']}"), ctx)
    att, st = current(); assert st["phase"] == "item"

    # --- finish the block quickly, then end early from the break screen
    while st["phase"] == "item":
        await B.on_button(upd_cb(f"a:{aid}:{st['ui']}:{st['item']['correct']}"), ctx)
        att, st = current()
    assert st["phase"] == "between", st["phase"]
    print("between:", bot.msgs[st["msg_id"]].text.replace("\n", " | "))
    await B.on_button(upd_cb(f"e:{aid}:{st['ui']}"), ctx)
    assert db.active_attempt(USER.id) is None
    done = db.finished_attempts(USER.id, 1)[0]; res = json.loads(done["result"])
    last_photo = max((m for m in bot.msgs.values() if m.kind == "photo"), key=lambda m: m.message_id)
    print("result caption:", last_photo.caption.replace("\n", " | "))
    print("tested:", res["tested"], "complete:", res["complete"])

    # --- details, history, last card
    await B.on_button(upd_cb(f"d:{done['id']}"), ctx)
    last_text = max((m for m in bot.msgs.values() if m.kind == "text"), key=lambda m: m.message_id)
    print("details:\n" + last_text.text)
    await B.on_button(upd_cb("m:hist"), ctx)
    last_text = max((m for m in bot.msgs.values() if m.kind == "text"), key=lambda m: m.message_id)
    print("history:", last_text.text.replace("\n", " | "))
    await B.on_button(upd_cb("d:last"), ctx)

    # --- new test, then drop it
    await B.on_button(upd_cb("m:again"), ctx)
    await B.on_button(upd_cb("m:full"), ctx)      # age known now -> straight to rules
    att, st = current(); assert st["phase"] == "rules" and att["mode"] == "full"
    await B.cmd_start(upd_text("/start"), ctx)
    await B.on_button(upd_cb(f"y:{att['id']}"), ctx)
    assert db.active_attempt(USER.id) is None
    print("dropped OK; menu:", buttons(bot.msgs[db.get_user(USER.id)["menu_msg"]]))
    # --- typing outside a test brings the menu, about works
    await B.on_text(upd_text("привет"), ctx)
    await B.cmd_about(upd_text("/about"), ctx)
    print("ALL PATHS OK")
    for t in asyncio.all_tasks():
        if t is not asyncio.current_task(): t.cancel()

asyncio.run(main())
