"""Weekly limits (and other long ones) of Claude and Codex, alone and in «🤝 Вместе», with a fake Telegram, a fake Claude
and a fake Codex: python tests/limits_weekly.py"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import *
from harness import asyncio, bot, time, b, USER, written, json, TMP

DAY = 86400
WINDOW = Path(str(TMP / "calls.jsonl") + ".window")   # what the fake `codex app-server` reports


def mode(mkey):
    bot.state.setdefault(str(USER), {})["model"] = mkey
    return bot.chat_state(USER)


def codex_calls():
    return [c for c in calls() if c and c[0] == "codex" and c[1] == "exec"]


def claude_calls():
    return [c for c in calls() if c and c[0] != "codex"]


def prompts_to_codex():
    path = Path(str(TMP / "calls.jsonl") + ".prompts")
    return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


def folded():
    return [m.text.split("\n")[0] for m in b.log if m.message_id not in b.deleted and "<blockquote expandable>" in (m.text or "")]


def last(prefix):
    return next(m for m in reversed(b.log) if m.message_id not in b.deleted and m.text.startswith(prefix))


def watch_app():
    tasks = []
    app = NS(bot=b, job_queue=NS(run_once=lambda *a, **k: None), create_task=lambda coro: tasks.append(asyncio.create_task(coro)))
    return app, tasks


async def click(handler, data, message):
    """A button under a message the bot sent (not the task panel)."""
    answered = []
    async def answer(text=None): answered.append(text)
    async def edit(text, reply_markup=None): message.text, message.markup = text, reply_markup
    app, tasks = watch_app()
    q = NS(data=data, message=message, answer=answer, edit_message_text=edit)
    await handler(NS(effective_user=user, effective_chat=chat, callback_query=q, message=None), NS(bot=b, application=app))
    for t in tasks:
        await t
    return answered


async def no_usage():
    return None
bot.fetch_usage = no_usage             # never the real account


async def main():
    (TMP / "calls.jsonl").touch()

    # ---- one agent: Claude's weekly limit ----
    fresh(); WINDOW.unlink(missing_ok=True)
    st = mode("opus_high")
    await send("WEEKLY сделай задачу")
    notice = last("⛔️ Не выполнено")
    assert notice.text.startswith("⛔️ Не выполнено: у Claude закончился недельный лимит · Opus high"), notice.text
    assert b.buttons(notice) == ["➡️ Передать Sol medium", "✖️ Не продолжать автоматически"], b.buttons(notice)
    assert st["limit_kind"] == "seven_day" and abs(st["limit_until"] - (time.time() + 3 * DAY)) < 60, st
    assert "⛔️ Claude: недельный лимит до" in b.texts()[-1] and b.texts()[-1].startswith("👨‍💻 Покодим?"), b.texts()[-1]
    pending, = st["resume"]
    assert pending["handover"] == "codex_work" and pending["kind"] == "seven_day", pending
    nx = len(codex_calls())
    await click(bot.handle_handover, f"handover:{pending['id']}", notice)
    assert notice.text.endswith("➡️ Передано Sol medium") and not notice.markup, notice.text
    assert len(codex_calls()) - nx == 1 and "resume" not in codex_calls()[-1], "a session of its own"
    handed = prompts_to_codex()[-1]
    assert "Эту задачу начал Opus high, но у него закончился недельный лимит до" in handed, handed
    assert "У тебя нет сети" in handed and "Запрос пользователя:\nWEEKLY сделай задачу" in handed, handed
    assert b.replies()[-1].startswith("✅ Выполнено · Sol medium") and "доделал за напарника" in b.replies()[-1], b.replies()
    assert not any(x.startswith("🔄") for x in b.texts()), "the button has said it"
    assert not st["resume"] and st["codex_session"] and st["model"] == "opus_high", st
    assert "передана от Opus high" in written[-1], written[-1]
    assert await click(bot.handle_handover, f"handover:{pending['id']}", notice) == ["Задача уже не ждёт"]
    await idle()

    # ... a 5-hour limit is waited out: no handover
    fresh()
    st = mode("opus_high")
    await send("LIMIT задача")
    notice = last("⛔️ Не выполнено")
    assert b.buttons(notice) == ["✖️ Не продолжать автоматически"], b.buttons(notice)
    assert st["limit_kind"] == "five_hour" and "⛔️ Claude" not in b.texts()[-1], b.texts()[-1]
    await idle()

    # ---- one agent: Codex's weekly limit ----
    fresh()
    st = mode("codex_work")
    await send("CODEX_WEEKLY задача")
    notice = last("⛔️ Не выполнено")
    assert notice.text.startswith("⛔️ Не выполнено: у Codex закончился недельный лимит · Sol medium"), notice.text
    assert b.buttons(notice) == ["➡️ Передать Opus high", "✖️ Не продолжать автоматически"], b.buttons(notice)
    assert st["codex_limit_kind"] == "seven_day" and st["codex_limit_until"] > time.time() + 3 * DAY, st
    assert not st.get("limit_until"), "Claude's limits are apart"
    assert "⛔️ Codex: недельный лимит до" in b.texts()[-1], b.texts()[-1]
    nc = len(claude_calls())
    await click(bot.handle_handover, f"handover:{st['resume'][0]['id']}", notice)
    assert len(claude_calls()) - nc == 1 and b.replies()[-1].startswith("✅ Выполнено · Opus high"), b.replies()
    assert "Эту задачу начал Sol medium" in b.replies()[-1] and "У тебя нет сети" not in b.replies()[-1]
    await idle()

    # ... the reset time comes: Codex is asked (it costs nothing) and the owner hears it is back
    fresh()
    st = mode("codex_work")
    st.update(codex_limit_until=time.time() - 1, codex_limit_kind="seven_day")
    WINDOW.write_text("weekly")        # still out: the new reset time is noted
    app, tasks = watch_app()
    await bot._limit_watch(app)
    assert st["codex_limit_until"] > time.time() + 3 * DAY and not any("Лимиты Codex" in x for x in b.texts())
    st["codex_limit_until"] = time.time() - 1
    WINDOW.write_text("free")
    await bot._limit_watch(app)
    assert not st["codex_limit_until"] and b.texts()[-2:] and "✅ Лимиты Codex возобновились" in b.texts(), b.texts()

    # ---- Claude's usage: Opus's own weekly limit holds back Opus, not Sonnet ----
    fresh()
    st = mode("sonnet")
    async def opus_out():
        return {"five_hour": (20, time.time() + 3600), "seven_day": (50, time.time() + DAY),
                "seven_day_opus": (100, time.time() + 2 * DAY)}
    bot.fetch_usage = opus_out
    for mkey, msg in (("sonnet", 51), ("opus_high", 52)):
        st.setdefault("resume", []).append({"id": mkey, "chat": USER, "msg": msg, "prompt": f"дело {mkey}", "log_text": "",
                                            "attachments": [], "session": None, "model": mkey, "not_before": 0})
    app, tasks = watch_app()
    await bot._limit_watch(app)
    assert st["limit_kind"] == "seven_day_opus" and st["limit_until"] > time.time() + DAY, st
    assert len(tasks) == 1 and bot.resuming == {"sonnet"}, bot.resuming
    await tasks[0]
    assert b.replies()[-1].startswith("✅ Выполнено · Sonnet"), b.replies()
    assert [p["id"] for p in st["resume"]] == ["opus_high"], st["resume"]
    bot.fetch_usage = no_usage
    await idle()

    # ---- «Вместе»: Codex is out for the week at the review — Claude does it alone, nobody waits ----
    fresh(); WINDOW.unlink(missing_ok=True)
    st = mode(bot.DUO)
    nc, nx = len(claude_calls()), len(codex_calls())
    await send("CODEX_WEEKLY задача")
    assert folded() == ["🧠 Opus max · черновик → ревью Astra ultra"], folded()
    assert any(x.startswith("⛔️ Astra ultra: недельный лимит до") and x.endswith("· ревью не будет, итог за Opus max")
               for x in b.texts()), b.texts()
    final = b.replies()[-1]
    assert final.startswith("🤝 Мы закончили · Opus max без ревью Astra ultra (недельный лимит до"), final
    assert "Ревью не будет" in final and "субагенту с чистым контекстом" in final, "a fresh look instead of the review"
    assert len(claude_calls()) - nc == 2 and len(codex_calls()) - nx == 1 and not st.get("resume"), b.texts()
    assert st["codex_limit_kind"] == "seven_day" and st["codex_limit_until"] > time.time() + 3 * DAY
    assert "⛔️ Codex: недельный лимит до" in b.texts()[-1], b.texts()[-1]
    # the next task doesn't start Codex at all, and doesn't offer Opus to hand work to it
    fresh(); st = mode(bot.DUO)
    st.update(codex_limit_until=time.time() + 4 * DAY, codex_limit_kind="seven_day")
    nc, nx = len(claude_calls()), len(codex_calls())
    await send("CODEX_LGTM ещё задача")
    assert len(codex_calls()) == nx and len(claude_calls()) - nc == 2, (claude_calls()[nc:], codex_calls()[nx:])
    assert folded() == ["🧠 Opus max · черновик"], folded()
    draft = next(m.text for m in b.log if "<blockquote expandable>" in (m.text or ""))
    assert "exec -m gpt-6.2-astra" not in draft, "no help offered from an agent who is out"
    assert not any(x.startswith("⛔️ Astra ultra") for x in b.texts()), "known before: the prompt and the result say it"
    assert b.replies()[-1].startswith("🤝 Мы закончили · Opus max без ревью Astra ultra (недельный лимит до"), b.replies()[-1]
    await idle()

    # ---- «Вместе»: Claude is out for the week — Codex takes it all ----
    fresh(); st = mode(bot.DUO)
    nc, nx = len(claude_calls()), len(codex_calls())
    await send("WEEKLY задача")
    texts = b.texts()
    assert any(x.startswith("⛔️ Opus max: недельный лимит до") and x.endswith("· задачу делает Astra ultra") for x in texts), texts
    assert folded() == ["🧠 Astra ultra · черновик"], folded()
    alone = prompts_to_codex()[-2]
    assert "задачу целиком делаешь ты" in alone and "У тебя нет сети" in alone and "Opus max недоступен (недельный лимит до" in alone
    assert "Ревью не будет (Opus max: недельный лимит до" in prompts_to_codex()[-1], prompts_to_codex()[-1]
    final = b.replies()[-1]
    assert final.startswith("🤝 Мы закончили · Astra ultra без ревью Opus max (недельный лимит до"), final
    assert "итог от codex после самопроверки" in final, final
    assert len(claude_calls()) - nc == 1 and len(codex_calls()) - nx == 2 and not st.get("resume")
    assert st["limit_kind"] == "seven_day" and "⛔️ Claude: недельный лимит до" in b.texts()[-1]
    pair = st["duo_session"]
    # the next task: no Claude at all; /btw goes to Codex too
    fresh(); st = mode(bot.DUO)
    st.update(limit_until=time.time() + 3 * DAY, limit_kind="seven_day", duo_session=pair, mode="continue")
    nc, nx = len(claude_calls()), len(codex_calls())
    await send("ещё задача")
    assert len(claude_calls()) == nc and len(codex_calls()) - nx == 2, "Claude is not even started"
    assert not any(x.startswith("⛔️ Opus max") for x in b.texts()) and b.replies()[-1].startswith("🤝 Мы закончили · Astra ultra")
    n = len(codex_calls())
    await bot.handle_btw(text("/btw что сделали?"), ctx)
    side = codex_calls()[n]
    assert "read-only" in side and "fork" in side and side[side.index("fork") + 1] == st["duo_session"]["codex"], side
    assert b.btw() and b.btw()[-1].startswith("💬 Astra ultra · ⏱"), b.texts()
    await idle()

    # ---- «Вместе»: Claude runs out for the week at the final step — Astra applies its own review ----
    fresh(); st = mode(bot.DUO)
    await send("LEAD_GONE_AFTER_REVIEW задача")
    assert folded() == ["🧠 Opus max · черновик → ревью Astra ultra", "🔍 Astra ultra · ревью → итог Opus max"], folded()
    assert any(x.startswith("⛔️ Opus max: недельный лимит до") and x.endswith("· итог за Astra ultra") for x in b.texts())
    takeover = prompts_to_codex()[-1]
    assert "Своё ревью его работы ты уже написал" in takeover and "Отчёт Opus max:" in takeover, takeover
    assert "LEAD_GONE_AFTER_REVIEW задача" in takeover and "У тебя нет сети" in takeover
    final = b.replies()[-1]
    assert final.startswith("🤝 Мы закончили · Opus max + Astra ultra, итог за Astra ultra (у Opus max недельный лимит до")
    assert "итог от codex" in final and not st.get("resume"), final
    await idle()

    # ---- «Вместе»: both out for long — the task waits for the one back sooner ----
    fresh(); st = mode(bot.DUO)
    await send("WEEKLY CODEX_WEEKLY задача")
    paused = last("⛔️ Пауза")
    assert paused.text.startswith("⛔️ Пауза: у Opus max недельный лимит до") and ", у Astra ultra недельный лимит до" in paused.text
    assert "Продолжит Opus max: освободится раньше" in paused.text and b.buttons(paused) == ["✖️ Не продолжать автоматически"]
    pending, = st["resume"]
    assert pending["waits"] == "claude" and abs(pending["not_before"] - (time.time() + 3 * DAY + 60)) < 60, pending
    # nothing goes on before then: the other one is out as well
    app, tasks = watch_app()
    await bot._limit_watch(app)
    assert not tasks
    await idle()

    # ---- «Вместе»: Claude is out for a while — wait, or «⏩ Без Opus max» and Codex goes on now ----
    fresh(); WINDOW.unlink(missing_ok=True); st = mode(bot.DUO)
    await send("LIMIT задача")
    paused = last("⛔️ Пауза")
    assert b.buttons(paused) == ["⏩ Без Opus max", "✖️ Не продолжать автоматически"], b.buttons(paused)
    pending, = st["resume"]
    nc, nx = len(claude_calls()), len(codex_calls())
    await click(bot.handle_duo_skip, f"duo_skip:{pending['id']}:claude", paused)
    assert paused.text.endswith("⏩ Продолжает Astra ultra") and not paused.markup, paused.text
    assert len(claude_calls()) == nc and len(codex_calls()) - nx == 2, "Codex does it all, Claude isn't asked"
    assert "Opus max недоступен (не ждали лимит)" in prompts_to_codex()[-2], prompts_to_codex()[-2]
    assert b.replies()[-1].startswith("🤝 Мы закончили · Astra ultra без ревью Opus max (не ждали лимит)"), b.replies()[-1]
    assert not any(x.startswith("🔄") for x in b.texts()) and not st.get("resume")
    await idle()

    # ---- «Вместе» waits for Claude's 5-hour limit, then Claude turns out to be out for the week: Codex goes on at once ----
    fresh(); st = mode(bot.DUO)
    await send("LIMIT задача")
    pending, = st["resume"]
    assert pending["waits"] == "claude" and pending["not_before"] > time.time() + 3000
    pending["prompt"] = pending["prompt"].replace("LIMIT ", "")
    async def week_out():
        return {"five_hour": (100, time.time() + 3600), "seven_day": (100, time.time() + 3 * DAY)}
    bot.fetch_usage = week_out
    app, tasks = watch_app()
    await bot._limit_watch(app)
    assert st["limit_kind"] == "seven_day" and len(tasks) == 1, (st.get("limit_kind"), tasks)
    await tasks[0]
    assert any(x.startswith(f"🔄 Задача №{pending['msg']}: у Opus max недельный лимит до") and
               x.endswith("— дальше её делает Astra ultra") for x in b.texts()), b.texts()
    assert b.replies()[-1].startswith("🤝 Мы закончили · Astra ultra без ревью Opus max (недельный лимит до"), b.replies()[-1]
    assert "подготовил заметки" not in prompts_to_codex()[-2], "its own notes are in its own session"
    bot.fetch_usage = no_usage
    await idle()

    assert not bot.running_tasks and not bot.active_runs and not any(bot.chat_pending.values())
    print("OK")

asyncio.run(asyncio.wait_for(main(), 180))
