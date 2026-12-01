"""The bot with a fake Telegram and a fake Claude: no network, no tokens. python tests/flows.py"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import *
from harness import asyncio, bot, time, b, ctx, USER, written, os, TMP


async def main():
    # the bot starts: handlers, commands, stale state
    built = {}
    real_run = bot.Application.run_polling
    bot.Application.run_polling = lambda self, **kw: built.update(app=self)
    bot.main()
    bot.Application.run_polling = real_run
    handlers = [h for group in built["app"].handlers.values() for h in group]
    assert any(getattr(h, "pattern", None) and h.pattern.pattern == "^run:" for h in handlers)
    assert any("btw" in getattr(h, "commands", ()) for h in handlers)
    await bot.on_startup(NS(bot=b))
    assert [c.command for c in b.commands] == ["continue", "new", "btw"], b.commands
    fresh()

    # an ordinary task: the buttons are there while it runs, then gone, and the answer and the prompt remain
    m, t = start("SLOW 0.5 первая задача")
    await until(lambda: bot.active_runs and b.panel(), what="the panel")
    p = b.panel()
    assert b.buttons(p) == ["⏹ Остановить", "💬 /btw", "➕ Вдогонку", "👥 Ещё агент"] and p.silent is True and p.text == "🧠 Opus high", (b.buttons(p), p.text)
    await t
    assert p.message_id in b.deleted and not bot.active_runs and not bot.asking
    assert b.replies()[0].startswith("✅ Выполнено · Opus high\n⏱") and "ответ на: SLOW 0.5 первая задача" in b.replies()[0], b.texts()
    assert b.texts()[-1].startswith("👨‍💻 Покодим?"), b.texts()
    session = bot.state[str(USER)]["session"]
    assert session and bot.state[str(USER)]["mode"] == "continue"
    assert "--input-format" in calls()[-1] and "--replay-user-messages" in calls()[-1] and "--resume" not in calls()[-1]

    # the next task continues the session
    await send("вторая")
    assert calls()[-1][calls()[-1].index("--resume") + 1] == session

    # a message during the task goes straight into it: one answer for both, no queue
    fresh()
    n = len(calls())
    m, t = start("SLOW 1 задача")
    await until(lambda: bot.active_runs and current_run().session, what="started")
    panel_before = b.panel()
    f = await send("пояснение вдогонку")
    assert f.reactions == ["👀"], f.reactions
    assert panel_before.message_id in b.deleted and b.panel() is not panel_before, "the buttons move to the bottom"
    await t
    assert f.reactions == ["👀", "👌"], f.reactions
    assert len(calls()) == n + 1 and len(b.replies()) == 1 and "задача + пояснение вдогонку" in b.replies()[0], b.texts()
    assert not any("В очереди" in x for x in b.texts())
    assert "➕ пояснение вдогонку" in written[-1] and "ответ на" in written[-1]

    # several at once, and the button says the same thing
    fresh()
    m, t = start("SLOW 1 задача")
    await until(lambda: bot.active_runs and b.panel() and current_run().session, what="started")
    await press("run:more")
    assert b.panel().text == "➕ Что добавить?" and b.buttons(b.panel()) == ["⬅️ Назад"]
    await press("run:back")
    assert b.panel().text == "🧠 Opus high" and len(b.buttons(b.panel())) == 4
    await press("run:more")
    f1 = await send("раз")
    assert b.panel().text == "🧠 Opus high" and not bot.asking
    f2 = await send("два")
    await t
    assert "задача + раз + два" in b.replies()[0] and f1.reactions[-1] == f2.reactions[-1] == "👌", b.texts()

    # sent too late for the turn: a second answer, the buttons stay until it is really over
    fresh()
    m, t = start("BG 0.8 запусти в фоне")
    await until(lambda: any("запустил в фоне" in x for x in b.texts()), what="the first answer")
    assert bot.active_runs and b.panel(), "still running"
    f = await send("пока оно идёт: вопрос")
    await until(lambda: any("ответ на: пока оно идёт" in x for x in b.texts()), what="the answer to the message")
    await t
    replies = b.replies()
    assert len(replies) == 3 and "фоновая задача закончилась" in replies[-1], b.texts()
    assert all(not x.startswith("❌") for x in replies), replies

    # stop: at once, the session stays, the next message continues it
    fresh()
    m, t = start("SLOW 30 долгая задача")
    await until(lambda: bot.active_runs and b.panel() and current_run().session, what="started")
    run = current_run(); session = run.session; began = time.time()
    await press("run:stop")
    assert b.panel().text == "⏹ Останавливаю…" and not b.panel().markup, b.panel().text
    await t
    assert time.time() - began < 2, "the interrupt is immediate"
    assert b.replies() == [x for x in b.texts() if x.startswith("⏹ Остановлено")] and len(b.replies()) == 1, b.texts()
    assert "⏹ остановлено" in written[-1]
    assert bot.state[str(USER)]["session"] == session and bot.state[str(USER)]["mode"] == "continue"
    await send("теперь другое")
    assert calls()[-1][calls()[-1].index("--resume") + 1] == session

    # stop means everything: a follow-up Claude hasn't taken yet doesn't start after the interrupt
    fresh()
    mark = TMP / "mark.txt"
    m, t = start("SLOW 30 задача")
    await until(lambda: bot.active_runs and current_run().session, what="started")
    await send(f"MARK {mark} и ещё вот это")
    await press("run:stop"); await t
    await asyncio.sleep(0.5)
    assert not mark.exists() and len(b.replies()) == 1 and b.replies()[0].startswith("⏹ Остановлено"), b.texts()

    # a stop pressed too late doesn't take the answer away
    fresh()
    m, t = start("задача")
    await until(lambda: any("ответ на" in str(x) for x in written) or bot.active_runs, what="started")
    await until(lambda: bot.active_runs and current_run().proc and not current_run().accepting, what="the answer is in")
    bot.request_stop(current_run())
    await t
    assert b.replies()[0].startswith("✅") and "ответ на: задача" in b.replies()[0], b.texts()

    # a process that ignores the interrupt is killed, with whatever it started
    fresh()
    m, t = start("DEAF SLOW 30 упрямая задача")
    await until(lambda: bot.active_runs and current_run().session, what="started")
    run = current_run(); began = time.time(); await press("run:stop"); await t
    assert time.time() - began < 3 and run.proc.returncode is not None and any("Остановлено" in x for x in b.texts()), b.texts()

    # a stale panel is cleaned up
    fresh()
    old = Msg(b, "старое")
    a = await press("run:stop", old)
    assert a == ["Это сообщение устарело"] and old.message_id in b.deleted

    # /btw from a button: the task doesn't notice, its session stays as it is
    fresh()
    await send("создай сессию")
    session = bot.state[str(USER)]["session"]
    n = len(calls())
    m, t = start("SLOW 1.5 основная")
    await until(lambda: bot.active_runs and b.panel() and current_run().session, what="started")
    main_session = current_run().session
    await press("run:btw")
    assert b.panel().text == "💬 Какой вопрос?"
    q = await send("сколько времени?")
    assert b.panel().text == "🧠 Opus high" and not bot.asking
    side = calls()[n + 1]
    assert side[side.index("--resume") + 1] == main_session and "--fork-session" in side and "--no-session-persistence" in side
    assert side[side.index("--effort") + 1] == bot.BTW_EFFORT
    said = b.btw()
    assert len(said) == 1 and "сколько времени?" in said[0] and "Побочный вопрос" in said[0], b.texts()
    assert bot.active_runs and not q.reactions
    await t
    assert "ответ на: SLOW 1.5 основная" in b.replies()[-1] and "сколько времени" not in b.replies()[-1]
    assert any("(/btw)" in w for w in written)

    # /btw as a command, with the question or asking for it, while idle too
    fresh()
    n = len(calls())
    await send("сессия для вопроса")
    session = bot.state[str(USER)]["session"]
    await bot.handle_btw(text("/btw а если\nв две строки?"), ctx)
    side = calls()[n + 1]
    assert "--fork-session" in side and side[side.index("--resume") + 1] == session, side
    assert bot.state[str(USER)]["session"] == session, "a side question doesn't move the session"
    assert any("в две строки" in x for x in b.texts()) and b.texts()[-1].startswith("👨‍💻 Покодим?"), b.texts()
    fresh()
    await bot.handle_btw(text("/btw"), ctx)
    assert b.texts()[-1] == "💬 Какой вопрос?" and bot.asking[USER][0] == "btw"
    n = len(calls())
    await send("вопрос в следующем сообщении")
    assert not bot.asking and "💬 Какой вопрос?" not in b.texts() and "--no-session-persistence" in calls()[n], b.texts()
    fresh()
    m, t = start("SLOW 0.6 задача")
    await until(lambda: bot.active_runs and b.panel(), what="started")
    await bot.handle_btw(text("/btw"), ctx)
    assert b.panel().text == "💬 Какой вопрос?"
    await t
    assert not bot.asking

    # two side questions take turns: never three Claudes on this server
    fresh()
    began = time.time()
    await asyncio.gather(bot.handle_btw(text("/btw SLOW 0.4 первый"), ctx), bot.handle_btw(text("/btw SLOW 0.4 второй"), ctx))
    assert time.time() - began >= 0.8 and len(b.btw()) == 2

    # nothing goes on and the input is still open: the task doesn't hang
    fresh()
    began = time.time()
    await send("NOREPLAY задача")
    assert time.time() - began < 5 and len(b.replies()) == 2, b.texts()
    assert all(not x.startswith("❌") for x in b.replies()), b.texts()

    # Claude crashes: the error reaches the user, the next task works
    fresh()
    await send("CRASH")
    assert b.replies()[0].startswith("❌ Не удалось выполнить"), b.texts()
    await send("снова")
    assert b.replies()[-1].startswith("✅")

    # a usage limit: the follow-up is not forgotten when the task resumes
    fresh()
    m, t = start("SLOW 0.5 задача")
    await until(lambda: bot.active_runs and current_run().session, what="started")
    await send("LIMIT и ещё вот это")
    await t
    pending = bot.state[str(USER)].get("resume") or []
    assert pending and "Дополнение пользователя: LIMIT и ещё вот это" in pending[-1]["prompt"], (pending, b.texts())
    assert any("⛔️" in x for x in b.texts())
    bot.state[str(USER)]["resume"] = []

    # a secret in a follow-up: the message is deleted, the key is hidden in the answer and in the journal
    fresh()
    key = "sk-" + "a1B2" * 12
    m, t = start("SLOW 1 задача")
    await until(lambda: bot.active_runs and current_run().session, what="started")
    f = await send(f"ключ: {key}")
    await t
    assert f.message_id in b.deleted and m.message_id in b.deleted
    assert key not in "\n".join(b.texts()) and key not in "\n".join(written), b.texts()
    assert any(x.startswith("🔐") for x in b.texts()), b.texts()

    # telegram trouble: the panel and an answer survive a lost request
    fresh()
    b.fail_sends = 1
    m, t = start("SLOW 2.5 задача")
    await until(lambda: bot.active_runs and b.panel(), what="the panel after a failed send")
    b.fail_replies = 1
    await t
    assert b.replies(), b.texts()
    # an answer in the middle of a task is not lost either, and doesn't break the task
    fresh()
    b.fail_replies = 5
    m, t = start("BG 0.3 задача")
    await until(lambda: bot.active_runs and current_run().session, what="started")
    await until(lambda: b.fail_replies <= 2, 15, "retries")
    b.fail_replies = 0
    await t
    assert any("фоновая задача закончилась" in x for x in b.texts()), b.texts()

    # agy: no follow-ups, the message waits for its turn; stop works; /btw goes without the conversation
    fresh()
    bot.state.setdefault(str(USER), {})["model"] = bot.AGY
    bot.chat_state(USER)
    m, t = start("SLOW 1 задача для agy")
    await until(lambda: bot.active_runs and b.panel(), what="agy started")
    assert b.panel().text.startswith("🛸 agy")
    n = len(calls())
    await bot.handle_btw(text("/btw вопрос к agy"), ctx)
    assert "--conversation" not in calls()[n] and b.btw(), b.texts()
    t2 = asyncio.create_task(send("следующая задача"))
    await until(lambda: any("В очереди" in x for x in b.texts()), what="the queue")
    await asyncio.gather(t, t2)
    assert len([x for x in b.replies() if x.startswith("✅")]) == 2, b.texts()
    fresh()
    bot.state.setdefault(str(USER), {})["model"] = bot.AGY
    bot.chat_state(USER)
    m, t = start("SLOW 30 долгая задача для agy")
    await until(lambda: bot.active_runs and current_run().proc, what="agy started")
    began = time.time(); await press("run:stop"); await t
    assert time.time() - began < 2 and any("Остановлено" in x for x in b.texts()), b.texts()

    # Fable: its own row of buttons up to and including 17.11, then gone, and a chosen Fable falls back to Opus
    real_today = bot.today_vn
    bot.today_vn = lambda: bot.date(2026, 11, 17)
    fresh()
    await bot.send_prompt(b, USER)
    prompt = b.log[-1]
    rows = [[x.text for x in row] for row in prompt.markup.inline_keyboard]
    assert rows == [["🤝 Вместе"], ["Sonnet", "Sonnet max"], ["✅ Opus high", "Opus max"], ["Fable medium", "Fable high"], ["Luna low", "Sol medium", "Sol ultra", "Astra ultra"], ["🛸 agy", "🛸 agy medium", "🛸 agy max"]], rows
    async def press_prompt(data):
        answered = []
        async def answer(text=None): answered.append(text)
        async def edit(text, reply_markup=None): prompt.text, prompt.markup = text, reply_markup
        q = NS(data=data, message=prompt, answer=answer, edit_message_text=edit)
        await bot.handle_button(NS(effective_user=user, effective_chat=chat, callback_query=q, message=None), ctx)
        return answered
    assert await press_prompt("model:fable_high") == ["Fable high"] and bot.state[str(USER)]["model"] == "fable_high"
    assert prompt.text.endswith("🧠 Fable high") and "✅ Fable high" in str(prompt.markup.to_dict()), prompt.text
    m, t = start("SLOW 0.3 задача для Fable")
    await until(lambda: bot.active_runs and b.panel(), what="Fable started")
    assert b.panel().text == "🧠 Fable high", b.panel().text
    await t
    args = calls()[-1]
    assert args[args.index("--model") + 1] == "fable" and args[args.index("--effort") + 1] == "high", args
    n = len(calls())
    await bot.handle_btw(text("/btw вопрос к Fable"), ctx)
    args = calls()[n]
    assert args[args.index("--model") + 1] == "fable" and args[args.index("--effort") + 1] == "medium", args
    await idle()
    # the day is over: the prompt on screen loses the row, an old button says why, the next task runs on Opus high
    fresh()
    bot.state.setdefault(str(USER), {})["model"] = "fable_medium"
    await bot.send_prompt(b, USER)
    prompt = b.log[-1]
    assert "Fable medium" in prompt.text
    bot.today_vn = lambda: bot.date(2026, 11, 18)
    await bot.drop_expired_models(ctx)
    rows = [[x.text for x in row] for row in prompt.markup.inline_keyboard]
    assert rows[-4:] == [["Sonnet", "Sonnet max"], ["✅ Opus high", "Opus max"], ["Luna low", "Sol medium", "Sol ultra", "Astra ultra"], ["🛸 agy", "🛸 agy medium", "🛸 agy max"]] and prompt.text.endswith("🧠 Opus high"), (rows, prompt.text)
    assert await press_prompt("model:fable_high") == ["Fable high был доступен до 17.11 включительно"]
    assert bot.state[str(USER)]["model"] == "fable_medium" and bot.model_key(bot.state[str(USER)]) == "opus_high"
    m, t = start("SLOW 0.3 задача после 17.11")
    await until(lambda: bot.active_runs and b.panel(), what="started after the day")
    assert b.panel().text == "🧠 Opus high", b.panel().text
    await t
    args = calls()[-1]
    assert args[args.index("--model") + 1] == "opus" and args[args.index("--effort") + 1] == "high", args
    assert not bot.model_available("fable_medium") and bot.model_available("opus_max") and not bot.model_available(None)
    bot.today_vn = real_today
    jobs = [j for j in built["app"].job_queue.jobs() if j.callback is bot.drop_expired_models]
    if real_today() <= bot.date(2026, 11, 17):
        assert len(jobs) == 1 and jobs[0].job.trigger.run_date.astimezone(bot.VN_TZ).strftime("%d.%m %H:%M:%S") == "18.11 00:00:05", jobs
    await idle()

    # nothing is left behind
    assert not bot.running_tasks and not bot.active_runs and not any(bot.chat_pending.values())
    await asyncio.sleep(0.2)
    print("OK")

asyncio.run(asyncio.wait_for(main(), 120))
