"""Telegram failures: what TgRequest retries, and how a test survives a step that Telegram didn't take.
No network: a mock HTTP transport for TgRequest, the fake bot for the scenarios.
Run: ../.venv/bin/python run_network.py
"""
import asyncio, json, time
import httpx
from telegram import Bot
from telegram.error import NetworkError, TelegramError, TimedOut
from fake import *          # FakeBot, upd_cb, upd_text, current, buttons, wait_phase, B, db, bot, ctx, USER, digits

B.TgRequest.PAUSES = (0.01, 0.01)
for p in B.activity_log.LOG_DIR.glob("*.log"):     # the test journal (/tmp), counted at the end
    p.unlink()

# ---------- 1. TgRequest: which calls are repeated ----------

async def tg_call(script, call, retry=True):
    """One Bot API call over a mock transport; `script` — exceptions for the first HTTP attempts."""
    seen = []

    def handler(request):
        name = request.url.path.rsplit("/", 1)[-1]
        if name == "getMe":
            return httpx.Response(200, json={"ok": True, "result": {"id": 1, "is_bot": True, "first_name": "x",
                                                                    "username": "x_bot"}})
        seen.append(name)
        if script:
            raise script.pop(0)("boom", request=request)
        result = True if name == "deleteMessage" else {"message_id": 7, "date": 0, "text": "x",
                                                       "chat": {"id": 1, "type": "private"}}
        return httpx.Response(200, json={"ok": True, "result": result})

    tg = Bot("1:fake", request=B.TgRequest(httpx_kwargs={"transport": httpx.MockTransport(handler)}))
    await tg.initialize()
    try:
        if retry:
            await call(tg)
        else:
            with B.no_retry():
                await call(tg)
        return "ok", len(seen)
    except TelegramError as e:
        return type(e).__name__, len(seen)
    finally:
        await tg.shutdown()


async def test_request():
    edit = lambda tg: tg.edit_message_text("x", chat_id=1, message_id=7)
    send = lambda tg: tg.send_message(1, "x")
    delete = lambda tg: tg.delete_message(1, 7)
    cases = [
        ("edit, no answer in time -> repeated", [httpx.ReadTimeout], edit, True, ("ok", 2)),
        ("edit, connection reset -> repeated", [httpx.ReadError], edit, True, ("ok", 2)),
        ("edit, fails 3 times -> gives up", [httpx.ReadError] * 3, edit, True, ("NetworkError", 3)),
        ("edit under no_retry -> once", [httpx.ReadError], edit, False, ("NetworkError", 1)),
        ("delete, reset -> repeated", [httpx.ReadError], delete, True, ("ok", 2)),
        ("send, reset -> not repeated (could duplicate)", [httpx.ReadError], send, True, ("NetworkError", 1)),
        ("send, no answer -> not repeated", [httpx.ReadTimeout], send, True, ("TimedOut", 1)),
        ("send, no connection -> repeated", [httpx.ConnectError], send, True, ("ok", 2)),
        ("send, connect timeout -> repeated", [httpx.ConnectTimeout], send, True, ("ok", 2)),
    ]
    for title, script, call, retry, want in cases:
        got = await tg_call(list(script), call, retry)
        assert got == want, f"{title}: got {got}, want {want}"
        print(f"  ok  {title}")


# ---------- 2. the test flow when a step fails (fake bot) ----------

patched = []


def fail(method, times=1, applied=False, when=None, exc=lambda: TimedOut()):
    """The next `times` calls of bot.<method> (those matching `when`) raise `exc`; with `applied` the call
    is done first — Telegram did it, but the answer got lost on the way."""
    prev = getattr(bot, method)
    left = [times]

    async def wrapper(*a, **k):
        if left[0] > 0 and (when is None or when(*a, **k)):
            left[0] -= 1
            if applied:
                await prev(*a, **k)
            raise exc()
        return await prev(*a, **k)

    setattr(bot, method, wrapper)
    patched.append(method)


def heal():
    while patched:
        name = patched.pop()
        if name in vars(bot):
            delattr(bot, name)


def consistent(aid):
    """Every answer is stored once and counted once."""
    st = json.loads(db.get_attempt(aid, USER.id)["state"])
    rows = db.conn().execute("SELECT domain, idx FROM responses WHERE attempt_id=? AND practice=0", (aid,)).fetchall()
    pairs = [(r["domain"], r["idx"]) for r in rows]
    assert len(pairs) == len(set(pairs)), f"an item answered twice: {pairs}"
    assert len(pairs) == sum(st["n"].values()) == sum(len(v) for v in st["resp"].values()), (pairs, st["n"])
    return st


def last_response(aid):
    return db.conn().execute("SELECT * FROM responses WHERE attempt_id=? ORDER BY id DESC LIMIT 1", (aid,)).fetchone()


def screen(st):
    m = bot.msgs[st["msg_id"]]
    return m.text if m.kind == "text" else m.caption


async def go_on(aid):
    """Press «Продолжить» on the pause screen: a new item comes."""
    att, st = current()
    assert st["phase"] == "paused", st["phase"]
    await B.on_button(upd_cb(f"n:{aid}:{st['ui']}"), ctx)
    att, st = current()
    assert st["phase"] == "item", st["phase"]
    return st


async def test_flow():
    await B.cmd_start(upd_text("/start"), ctx)
    await B.on_button(upd_cb("m:full"), ctx)
    await B.on_text(upd_text("30"), ctx)
    att, st = current(); aid = att["id"]
    await B.on_button(upd_cb(f"r:{aid}:{st['ui']}"), ctx)
    att, st = current()
    await B.on_button(upd_cb(f"p:{aid}:{st['ui']}:{st['item']['correct']}"), ctx)
    att, st = current()
    await B.on_button(upd_cb(f"b:{aid}:{st['ui']}"), ctx)
    att, st = current(); assert st["phase"] == "item"

    # A. the incident of 01.11: the answer is taken, the next item doesn't reach Telegram
    n0, old_ui, old_msg = sum(st["n"].values()), st["ui"], st["msg_id"]
    fail("edit_message_media")
    await B.on_button(upd_cb(f"a:{aid}:{st['ui']}:{st['item']['correct']}"), ctx)
    heal()
    st = consistent(aid)
    assert sum(st["n"].values()) == n0 + 1 and st["phase"] == "paused" and screen(st) == B.LOST_TEXT
    assert old_msg not in bot.msgs, "the dead item stays in the chat"
    r = last_response(aid); assert r["correct"] == 1 and r["timed_out"] == 0
    await B.on_button(upd_cb(f"a:{aid}:{old_ui}:0"), ctx)          # the old item's button: nothing counted
    assert bot.log[-1] == ("answer", "Это сообщение устарело") and consistent(aid)["n"] == st["n"]
    st = await go_on(aid)
    print("  ok  A: the next item was not shown -> pause, the answer counted once")

    # B. Telegram did show the next item, but its reply was lost
    n0 = sum(st["n"].values())
    fail("edit_message_media", applied=True)
    await B.on_button(upd_cb(f"a:{aid}:{st['ui']}:{(st['item']['correct'] + 1) % 8}"), ctx)
    heal()
    st = consistent(aid)
    assert sum(st["n"].values()) == n0 + 1 and st["phase"] == "paused" and screen(st) == B.LOST_TEXT
    assert last_response(aid)["correct"] == 0
    st = await go_on(aid)
    print("  ok  B: shown but unconfirmed -> pause, the answer counted once")

    # C. even the pause doesn't get through: the error goes up, the DB is consistent, /start brings the test back
    n0 = sum(st["n"].values())
    fail("edit_message_media"); fail("send_message")
    try:
        await B.on_button(upd_cb(f"a:{aid}:{st['ui']}:{st['item']['correct']}"), ctx)
        raise AssertionError("the network error should reach the error handler")
    except TimedOut:
        pass
    heal()
    st = consistent(aid)
    assert sum(st["n"].values()) == n0 + 1 and st["phase"] == "paused"
    await B.cmd_start(upd_text("/start"), ctx)
    await B.on_button(upd_cb(f"z:{aid}"), ctx)
    att, st = current(); assert screen(st) == B.PAUSE_TEXT
    st = await go_on(aid)
    print("  ok  C: Telegram down for longer -> state kept, /start -> «Продолжить» works")

    # D. timer ticks that fail are skipped, the timer keeps going and the timeout still comes
    tick, grace = B.next_tick, B.GRACE
    B.next_tick = lambda left, limit: max(0.0, left - 0.15) if left > 0.3 else 0.0
    B.GRACE = 0.5
    B.cancel_timer(aid)
    st["deadline"] = time.time() + 1.0; db.save_state(aid, st)
    fail("edit_message_caption", times=2, exc=lambda: NetworkError("httpx.ReadError: "))
    mark = len(bot.log)
    B.arm_timer(bot, USER.id, aid, st)
    att, st = await wait_phase(["timeout"], timeout=5)
    heal(); B.next_tick = tick
    assert any(k == "edit_caption" for k, _ in bot.log[mark:]), "ticks stopped after a failure"
    assert last_response(aid)["timed_out"] == 1 and consistent(aid)
    await B.on_button(upd_cb(f"n:{aid}:{st['ui']}"), ctx)
    att, st = current(); assert st["phase"] == "item"
    print("  ok  D: failed timer ticks skipped, the timeout fired")

    # E. the «time is up» screen doesn't get through -> pause, the timeout counted once
    B.cancel_timer(aid)
    st["deadline"] = time.time() + 0.2; db.save_state(aid, st)
    fail("edit_message_media")
    B.arm_timer(bot, USER.id, aid, st)
    att, st = await wait_phase(["paused"], timeout=5)
    heal(); B.GRACE = grace
    assert screen(st) == B.LOST_TEXT and last_response(aid)["timed_out"] == 1 and consistent(aid)
    st = await go_on(aid)
    print("  ok  E: the timeout screen was lost -> pause")

    # F. answering the button press fails: the answer still counts
    n0 = sum(st["n"].values())
    u = upd_cb(f"a:{aid}:{st['ui']}:{st['item']['correct']}")
    async def broken(text=None): raise TimedOut()
    u.callback_query.answer = broken
    await B.on_button(u, ctx)
    st = consistent(aid); assert sum(st["n"].values()) == n0 + 1 and st["phase"] == "item"
    print("  ok  F: answerCallbackQuery failed, the answer counted")

    # G. a click that came in time but waited for the lock is not a timeout
    B.cancel_timer(aid)
    B.GRACE = 0.3
    st["deadline"] = time.time() + 0.3; db.save_state(aid, st)
    lock = B.lock_for(USER.id)
    await lock.acquire()
    task = asyncio.create_task(B.on_button(upd_cb(f"a:{aid}:{st['ui']}:{st['item']['correct']}"), ctx))
    await asyncio.sleep(1.0)            # the deadline passes while the click waits
    lock.release()
    await task
    B.GRACE = grace
    r = last_response(aid); assert r["timed_out"] == 0 and r["correct"] == 1, dict(r)
    att, st = current(); consistent(aid)
    print("  ok  G: the answer time is when the click arrived")

    # H. the bot died between an answer and the next item -> after the restart: pause
    B.cancel_timer(aid)
    st["phase"] = "answered"; st["ui"] += 1; db.save_state(aid, st)
    async def noop(*a, **k): pass
    bot.set_my_commands = noop; bot.set_my_short_description = noop; bot.set_my_description = noop
    await B.on_startup(SimpleNamespace(bot=bot))
    att, st = current(); assert st["phase"] == "paused" and screen(st) == B.PAUSE_TEXT
    st = await go_on(aid)
    print("  ok  H: restart in the middle of a step -> pause")

    # I. digit span: the prompt after the digits is lost -> pause; a digit is lost -> the trial is void
    B.cancel_timer(aid)
    st["block"] = 4; st["ui"] += 1; st["phase"] = "between"; db.save_state(aid, st)
    await B.on_button(upd_cb(f"c:{aid}:{st['ui']}"), ctx)
    att, st = current(); assert st["phase"] == "intro" and st["item"]["domain"] == "digits"
    fail("edit_message_text", when=lambda *a, **k: "✍️" in a[0])
    await B.on_button(upd_cb(f"sp:{aid}:{st['ui']}"), ctx)
    att, st = await wait_phase(["paused"])
    heal()
    assert screen(st) == B.LOST_TEXT
    await B.on_button(upd_cb(f"n:{aid}:{st['ui']}"), ctx)
    att, st = current(); assert st["phase"] == "intro"
    await B.on_button(upd_cb(f"sp:{aid}:{st['ui']}"), ctx)
    att, st = await wait_phase(["span_input"])
    await B.on_button(upd_cb(f"p:{aid}:{st['ui']}:s"), ctx)
    att, st = current(); assert st["phase"] == "practice_fb"
    n0 = sum(st["n"].values())
    fail("edit_message_text", when=lambda *a, **k: a[0] in digits.EMOJI.values())
    await B.on_button(upd_cb(f"b:{aid}:{st['ui']}"), ctx)
    att, st = await wait_phase(["paused"])
    heal()
    assert "Показ цифр прервался" in screen(st) and sum(consistent(aid)["n"].values()) == n0
    await B.on_button(upd_cb(f"n:{aid}:{st['ui']}"), ctx)
    att, st = await wait_phase(["span_input"])
    await B.on_text(upd_text(st["item"]["answer"]), ctx)
    att, st = await wait_phase(["span_input"])
    assert sum(consistent(aid)["n"].values()) == n0 + 1
    print("  ok  I: digit span — lost prompt -> pause, lost digit -> void trial, then answers count")

    # J. the result card is lost once -> sent again
    B.cancel_timer(aid)
    st["ui"] += 1; st["phase"] = "between"; db.save_state(aid, st)
    cards = sum(1 for m in bot.msgs.values() if m.kind == "photo" and "IQ" in (m.caption or ""))
    fail("send_photo")
    await B.on_button(upd_cb(f"e:{aid}:{st['ui']}"), ctx)
    heal()
    assert db.active_attempt(USER.id) is None
    assert sum(1 for m in bot.msgs.values() if m.kind == "photo" and "IQ" in (m.caption or "")) == cards + 1
    print("  ok  J: lost result card sent again")

    log_text = "".join(p.read_text() for p in B.activity_log.LOG_DIR.glob("*.log"))
    assert log_text.count("сбой связи с Telegram") >= 6, log_text


# ---------- 3. errors outside a test step ----------

async def test_errors():
    B.ADMIN_ID = 777
    B.last_error_notice = 0.0
    mark = len(bot.log)
    await B.on_error(None, SimpleNamespace(error=NetworkError("httpx.ReadError: "), bot=bot))
    assert len(bot.log) == mark, "a polling hiccup was reported to the admin"
    await B.on_error(None, SimpleNamespace(error=ValueError("boom"), bot=bot))
    assert any("IQ-бот: ValueError" in t for _, t in bot.log[mark:]), "a real error was not reported"
    print("  ok  polling hiccups are only logged, real errors still reach the admin")


async def main():
    print("TgRequest:")
    await test_request()
    print("test flow:")
    await test_flow()
    print("errors:")
    await test_errors()
    print("ALL NETWORK CASES OK")
    for t in asyncio.all_tasks():
        if t is not asyncio.current_task():
            t.cancel()

asyncio.run(main())
