"""«🤝 Вместе» and «👥 Ещё агент» with a fake Telegram, a fake Claude and a fake Codex: python tests/duo.py"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import *
from harness import asyncio, bot, time, b, ctx, USER, written, json, TMP

DUO_HEAD = "🤝 Мы закончили · Opus max + Astra ultra · ⏱"


def duo_mode():
    bot.state.setdefault(str(USER), {})["model"] = bot.DUO
    bot.chat_state(USER)


def codex_calls():
    return [c for c in calls() if c and c[0] == "codex" and c[1] == "exec"]


def claude_calls():
    return [c for c in calls() if c and c[0] != "codex"]


def prompts_to_codex():
    path = Path(str(TMP / "calls.jsonl") + ".prompts")
    return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


def folded():
    return [m for m in b.log if m.message_id not in b.deleted and "<blockquote expandable>" in (m.text or "")]


async def main():
    (TMP / "calls.jsonl").touch()
    # the prompt: the super button is on top, and it says who works
    fresh()
    await bot.send_prompt(b, USER)
    rows = [[x.text for x in row] for row in b.log[-1].markup.inline_keyboard]
    assert rows[0] == ["🤝 Вместе"], rows
    duo_mode()
    await bot.send_prompt(b, USER)
    assert b.log[-1].text.endswith("🤝 Opus max + Astra ultra"), b.log[-1].text

    # the whole round: Opus does it, Astra reviews, Opus finishes; every message says who wrote it
    fresh(); duo_mode()
    nc, nx = len(claude_calls()), len(codex_calls())
    m, t = start("SLOW 0.6 сделай задачу")
    await until(lambda: bot.active_runs and b.panel() and b.panel().text == "🤝 Opus max делает", what="the panel")
    assert b.buttons(b.panel()) == ["⏹ Остановить", "💬 /btw", "➕ Вдогонку", "👥 Ещё агент"]
    await t
    steps = [m.text.split("\n")[0] for m in folded()]
    assert steps == ["🧠 Opus max · черновик → ревью Astra ultra", "🔍 Astra ultra · ревью → итог Opus max"], steps
    assert all("<blockquote expandable>" in m.text for m in folded())
    assert "exec -m gpt-6.2-astra -s read-only" in folded()[0].text, "Opus may hand work to Astra itself"
    final = b.replies()[-1]
    assert final.startswith(DUO_HEAD) and "ответ на:" in final and "Ниже ревью Astra ultra" in final, b.texts()
    assert "[[CHANGES]]" not in "\n".join(b.texts()), "the marks are the agents' business"
    claude, codex = claude_calls()[nc:], codex_calls()[nx:]
    assert len(claude) == 2 and len(codex) == 1, (claude, codex)
    assert claude[0][claude[0].index("--model") + 1] == "opus" and claude[0][claude[0].index("--effort") + 1] == "max"
    assert "--resume" not in claude[0] and claude[1][claude[1].index("--resume") + 1], claude
    assert codex[0][codex[0].index("-m") + 1] == "gpt-6.2-astra" and "workspace-write" in codex[0] and "resume" not in codex[0]
    review = prompts_to_codex()[-1]
    assert "сделай задачу" in review and "Отчёт Opus max" in review and "файлы задачи не меняй" in review, review
    pair = bot.state[str(USER)]["duo_session"]
    assert set(pair) == {"claude", "codex"} and pair["claude"] == claude[1][claude[1].index("--resume") + 1], pair
    assert bot.state[str(USER)]["mode"] == "continue" and not bot.state[str(USER)].get("session"), "its own pair of sessions"
    assert written[-1].count("Opus max + Astra ultra") and "pytest -q" in written[-1], written[-1]
    # the next task continues both sessions
    await send("ещё одна")
    assert claude_calls()[-2][claude_calls()[-2].index("--resume") + 1] == pair["claude"]
    assert codex_calls()[-1][codex_calls()[-1].index("resume") + 1] == pair["codex"]
    await idle()

    # nothing to fix: no third step, the final message is the lead's answer
    fresh(); duo_mode()
    nc = len(claude_calls())
    await send("CODEX_LGTM простая задача")
    assert len(claude_calls()) - nc == 1, "no final step after a clean review"
    steps = [m.text.split("\n")[0] for m in folded()]
    assert steps[-1] == "🔍 Astra ultra · замечаний нет", steps
    assert b.replies()[-1].startswith(DUO_HEAD) and "простая задача" in b.replies()[-1]
    # ... unless the lead put off an action until after the review
    fresh(); duo_mode()
    nc = len(claude_calls())
    await send("CODEX_LGTM опубликуй\n[[PENDING-ACTIONS]]")
    assert len(claude_calls()) - nc == 2, "the put-off action is done in the final step"
    await idle()

    def watch_app():
        tasks = []
        app = NS(bot=b, job_queue=ctx.application.job_queue, create_task=lambda coro: tasks.append(asyncio.create_task(coro)))
        return app, tasks
    async def unknown():
        return None
    bot.fetch_usage = unknown
    def paused_msg():
        return next(m for m in reversed(b.log) if m.message_id not in b.deleted and m.text.startswith("⛔️ Пауза"))

    # Astra is out of limits: the review is worth the wait — the task pauses, then goes on with the review
    fresh(); duo_mode()
    nc = len(claude_calls())
    await send("CODEX_QUOTA задача")
    assert len(claude_calls()) - nc == 1, "Opus did its part and waits"
    paused = paused_msg()
    assert paused.text.startswith("⛔️ Пауза: у Astra ultra 5-часовой лимит до") and "Ждём ревью Astra ultra" in paused.text, paused.text
    assert b.buttons(paused) == ["⏩ Без ревью", "✖️ Не продолжать автоматически"], b.buttons(paused)
    st = bot.state[str(USER)]
    pending, = st["resume"]
    assert pending["waits"] == "codex" and pending["duo"]["step"] == "review" and pending["duo"]["draft"], pending
    assert not st.get("limit_until"), "Codex's limit doesn't stop Claude's tasks"
    pending["prompt"] = pending["prompt"].replace("CODEX_QUOTA ", "")
    pending["duo"]["draft"] = pending["duo"]["draft"].replace("CODEX_QUOTA ", "")
    pending["not_before"] = 0
    assert st["codex_limit_until"] > time.time(), "Codex's limit is noted: nothing is started for it meanwhile"
    st["codex_limit_until"] = None    # its reset time has come
    app, tasks = watch_app()
    await bot._limit_watch(app)
    assert len(tasks) == 1
    await tasks[0]
    assert b.replies()[-1].startswith(DUO_HEAD), b.replies()[-1]
    assert len(claude_calls()) - nc == 2 and not st.get("resume")
    await idle()

    # ... or the owner doesn't want to wait: «⏩ Без ревью», Opus finishes now
    fresh(); duo_mode()
    await send("CODEX_QUOTA задача")
    paused = paused_msg()
    pending, = bot.state[str(USER)]["resume"]
    answered = []
    async def answer(text=None): answered.append(text)
    async def edit(text, reply_markup=None): paused.text, paused.markup = text, reply_markup
    app, tasks = watch_app()
    q = NS(data=f"duo_skip:{pending['id']}", message=paused, answer=answer, edit_message_text=edit)
    await bot.handle_duo_skip(NS(effective_user=user, effective_chat=chat, callback_query=q, message=None), NS(bot=b, application=app))
    assert paused.text.endswith("⏩ Доделываю без ревью") and not paused.markup, paused.text
    await tasks[0]
    assert b.replies()[-1].startswith("🤝 Мы закончили · Opus max без ревью Astra ultra (не ждали лимит)"), b.replies()[-1]
    assert "Ревью не будет" in b.replies()[-1] and not any(x.startswith("🔄") for x in b.texts()), b.texts()
    assert not bot.state[str(USER)].get("resume")
    await idle()

    # Opus is out of limits: Astra makes notes meanwhile, the task waits for Opus — the code and the result are his
    fresh(); duo_mode()
    nx = len(codex_calls())
    await send("LIMIT задача")
    notes = [m.text for m in folded()]
    assert len(notes) == 1 and notes[0].startswith("🔍 Astra ultra · заметки, пока Opus max недоступен (5-часовой лимит до"), notes
    assert "подготовь для него" in prompts_to_codex()[-1] and len(codex_calls()) - nx == 1
    paused = paused_msg()
    assert paused.text.startswith("⛔️ Пауза: у Opus max 5-часовой лимит до") and "Итог за Opus max" in paused.text, paused.text
    assert b.buttons(paused) == ["⏩ Без Opus max", "✖️ Не продолжать автоматически"], b.buttons(paused)
    assert not any(x.startswith("🤝") for x in b.texts()), "nothing is finished without Opus"
    st = bot.state[str(USER)]
    pending, = st["resume"]
    assert pending["waits"] == "claude" and pending["duo"]["step"] == "draft" and pending["duo"]["prep"], pending
    assert st["limit_until"] > time.time()
    # Claude's limit is known now: another task doesn't start Claude at all, nor makes notes twice
    nc, nx = len(claude_calls()), len(codex_calls())
    await send("CODEX_LGTM ещё задача")
    assert len(claude_calls()) == nc and len(codex_calls()) - nx == 1, "notes once, no Claude"
    st["resume"] = [p for p in st["resume"] if p["id"] == pending["id"]]
    # the limit is over: the draft gets Astra's notes
    pending["prompt"] = pending["prompt"].replace("LIMIT ", "")
    pending["not_before"] = 0
    st["limit_until"] = None
    app, tasks = watch_app()
    await bot._limit_watch(app)
    await tasks[0]
    draft = [m.text for m in folded() if m.text.startswith("🧠 Opus max · черновик")]
    assert draft and "подготовил заметки" in draft[-1], draft
    assert b.replies()[-1].startswith(DUO_HEAD) and not st.get("resume"), b.replies()[-1]
    await idle()

    # Opus runs out at the final step: Astra doesn't take its place, the task waits for Opus
    fresh(); duo_mode()
    await send("LEAD_OUT_AFTER_REVIEW задача")
    paused = paused_msg()
    assert paused.text.startswith("⛔️ Пауза: у Opus max 5-часовой лимит до") and not any(x.startswith("🤝") for x in b.texts())
    st = bot.state[str(USER)]
    pending, = st["resume"]
    assert pending["waits"] == "claude" and pending["duo"]["step"] == "final" and pending["duo"]["review"], pending
    pending["duo"]["review"] = pending["duo"]["review"].replace("LIMIT ", "")
    pending["not_before"] = 0
    st["limit_until"] = None
    nc, nx = len(claude_calls()), len(codex_calls())
    app, tasks = watch_app()
    await bot._limit_watch(app)
    await tasks[0]
    assert len(claude_calls()) - nc == 1 and len(codex_calls()) == nx, "only the final step was left"
    assert b.replies()[-1].startswith(DUO_HEAD), b.replies()[-1]
    await idle()

    # both out: no notes either, the task waits for Opus, then the whole round goes on
    fresh(); duo_mode()
    await send("LIMIT CODEX_QUOTA задача")
    paused = paused_msg()
    assert paused.text.startswith("⛔️ Пауза: у Opus max 5-часовой лимит до") and "у Astra ultra 5-часовой лимит до" in paused.text, b.texts()
    assert "Продолжит Opus max: освободится раньше" in paused.text and not folded(), b.texts()
    assert b.buttons(paused) == ["✖️ Не продолжать автоматически"], "nobody to go on without the other"
    st = bot.state[str(USER)]
    pending, = st["resume"]
    assert pending["waits"] == "claude" and pending["duo"]["step"] == "draft" and not pending["duo"].get("prep")
    assert abs(pending["not_before"] - (time.time() + 3600 + 60)) < 30, "when Opus is back"
    pending["prompt"] = "задача после паузы"
    pending["not_before"] = 0
    st["limit_until"] = None
    st["codex_limit_until"] = None    # both are back
    app, tasks = watch_app()
    await bot._limit_watch(app)
    await tasks[0]
    assert any(x.startswith("🔄 После сброса лимита продолжаю задачу") and "Opus max + Astra ultra" in x for x in b.texts())
    assert b.replies()[-1].startswith(DUO_HEAD) and not st.get("resume"), b.replies()[-1]
    await idle()

    # Astra fails (not a limit): the error is shown, Opus finishes without the review
    fresh(); duo_mode()
    await send("CODEX_FAIL задача")
    assert any(x.startswith("⛔️ Astra ultra: ошибка (boom) · ревью не будет") for x in b.texts()), b.texts()
    assert b.replies()[-1].startswith("🤝 Мы закончили · Opus max без ревью Astra ultra (ошибка)"), b.replies()[-1]
    assert not bot.state[str(USER)].get("resume"), "an error is not waited out"
    # Opus fails: Astra doesn't take over, the task ends with the error
    fresh(); duo_mode()
    nx = len(codex_calls())
    await send("CRASH задача")
    assert b.replies()[-1].startswith("❌ Не удалось выполнить · Opus max + Astra ultra") and "Opus max:" in b.replies()[-1], b.texts()
    assert len(codex_calls()) == nx and not bot.state[str(USER)].get("resume")
    await idle()

    # stop: everything stops, Astra is not called
    fresh(); duo_mode()
    nx = len(codex_calls())
    m, t = start("SLOW 30 долгая задача")
    await until(lambda: bot.active_runs and current_run().proc and current_run().session, what="started")
    began = time.time()
    await press("run:stop")
    await t
    assert time.time() - began < 3 and len(codex_calls()) == nx, b.texts()
    assert b.replies()[-1].startswith("⏹ Остановлено · Opus max + Astra ultra"), b.replies()
    await idle()

    # a message while Astra reviews goes to the next step, nothing is lost
    fresh(); duo_mode()
    m, t = start("CODEX_SLOW 1.5 задача")
    await until(lambda: bot.active_runs and current_run().agent == "codex", what="the review")
    assert b.panel().text == "🤝 Astra ultra проверяет", b.panel().text
    f = await send("и проверь README")
    assert f.reactions == ["👀"]
    await t
    assert f.reactions == ["👀", "👌"], f.reactions
    final = b.replies()[-1]
    assert final.startswith(DUO_HEAD) and "пользователь дописал" in final and "и проверь README" in final, final
    assert "➕ и проверь README" in written[-1]
    await idle()

    # a restart during the review: the task resumes at the review, with what was said before
    fresh(); duo_mode()
    m, t = start("CODEX_SLOW 3 задача на перезапуск")
    await until(lambda: bot.active_runs and current_run().agent == "codex" and current_run().proc, what="the review")
    run = current_run()
    bot.shutting_down = True
    os.killpg(run.proc.pid, 15)
    await t
    bot.shutting_down = False
    st = bot.state[str(USER)]
    pending, = st["resume"]
    assert pending["interrupted"] and pending["duo"]["step"] == "review" and pending["duo"]["draft"], pending
    pending["prompt"] = pending["prompt"].replace("CODEX_SLOW 3 ", "")
    nc = len(claude_calls())
    tasks = []
    app = NS(bot=b, job_queue=ctx.application.job_queue, create_task=lambda coro: tasks.append(asyncio.create_task(coro)))
    await bot._limit_watch(app)
    await tasks[0]
    assert "Этот шаг прерывался" in prompts_to_codex()[-1] and len(claude_calls()) - nc == 1, "only the final step is left"
    assert b.replies()[-1].startswith(DUO_HEAD)
    await idle()

    # /btw in "Вместе": Opus answers from the pair's session
    fresh(); duo_mode()
    await send("CODEX_LGTM задача для сессии")
    pair = bot.state[str(USER)]["duo_session"]
    n = len(calls())
    await bot.handle_btw(text("/btw что сделали?"), ctx)
    side = calls()[n]
    assert side[side.index("--resume") + 1] == pair["claude"] and side[side.index("--model") + 1] == "opus", side
    assert b.btw() and b.btw()[-1].startswith("💬 Opus · ⏱"), b.texts()
    await idle()

    # «👥 Ещё агент»: Opus works, Sol starts next to it, both answer, each signs
    fresh()
    bot.state.setdefault(str(USER), {})["model"] = "opus_high"
    bot.chat_state(USER)
    m, t = start("SLOW 1.5 первая задача")
    await until(lambda: bot.active_runs and b.panel() and current_run().session, what="Opus started")
    opus_panel = b.panel()
    await press("run:agents", opus_panel)
    assert opus_panel.text == "👥 Кому?", opus_panel.text
    choice = b.buttons(opus_panel)
    assert choice == ["🤝 Вместе", "Sonnet", "Sonnet max", "Opus high", "Opus max", "Luna low", "Sol medium", "Sol ultra",
                      "Astra ultra", "🛸 agy", "🛸 agy medium", "🛸 agy max", "⬅️ Назад"], choice
    await press("run:back", opus_panel)
    assert opus_panel.text == "🧠 Opus high" and not bot.asking
    await press("run:agents", opus_panel)
    await press("run:pick:codex_work", opus_panel)
    assert opus_panel.text == "✍️ Что поручить Sol medium?" and bot.asking[USER] == ("new", "codex_work", "codex_work")
    t2 = asyncio.create_task(send("CODEX_SLOW 0.5 вторая задача"))
    await until(lambda: len(bot.active_runs) == 2, what="two agents at once")
    assert not bot.asking and opus_panel.text == "🧠 Opus high", opus_panel.text
    assert {r.mkey for r in bot.active_runs.values()} == {"opus_high", "codex_work"}
    await until(lambda: units["calls"] and units["calls"][-1][0] == "stop", what="the spare units stopped")
    assert set(units["calls"][-1][1:]) == set(bot.SPARE_UNITS) and "gonka-bounty-watch.timer" not in bot.SPARE_UNITS
    note = next(m for m in b.log if m.text == bot.spare_note(bot.SPARE_UNITS))
    assert note.text == ("⏸ Пока работают два агента, на паузе: мониторинг PR, обновление выжимки по Gonka, бот anki, "
                         "бот iq, бот philo, бот faces"), note.text
    assert note.silent and bot.state[str(USER)]["paused_units"]
    await asyncio.gather(t, t2)
    await until(lambda: units["calls"][-1][0] == "start" and not bot.spare_jobs, what="started again")
    assert note.message_id in b.deleted and not bot.state[str(USER)]["paused_units"] and units["active"] == set(bot.SPARE_UNITS)
    replies = b.replies()
    assert any(x.startswith("✅ Выполнено · Opus high") and "первая задача" in x for x in replies), replies
    assert any(x.startswith("✅ Выполнено · Sol medium") for x in replies), replies
    assert not any("В очереди" in x for x in b.texts()), "the second agent didn't wait"
    assert bot.state[str(USER)]["model"] == "opus_high", "the chosen agent is for one task, the default stays"
    assert b.texts()[-1].startswith("👨‍💻 Покодим?"), b.texts()
    # a busy engine: the second task runs in its second lane. Opus works, Opus max starts next to it in a copy of the
    # conversation and signs with ②; the engine's conversation stays the first one's and learns what the second did
    bot.state[str(USER)]["mode"] = "continue"
    m, t = start("SLOW 1.5 опять Opus")
    await until(lambda: bot.active_runs and b.panel() and current_run().session, what="Opus again")
    main_session = current_run().session
    first_panel = b.panel()
    await press("run:agents", first_panel)
    assert "Opus max" in b.buttons(first_panel) and "Sonnet" in b.buttons(first_panel), b.buttons(first_panel)
    await press("run:pick:opus_max", first_panel)
    assert first_panel.text == "✍️ Что поручить Opus max?", first_panel.text
    n = len(calls())
    t2 = asyncio.create_task(send("SLOW 1 параллельная задача"))
    await until(lambda: (USER, "session#2") in bot.active_runs and bot.active_runs[USER, "session#2"].panel,
                what="the second lane")
    lane = bot.active_runs[USER, "session#2"]
    assert lane.title() == "🧠 Opus max ②", lane.title()
    await until(lambda: any("--fork-session" in c for c in calls()[n:]), what="the fork started")
    fork = next(c for c in calls()[n:] if "--fork-session" in c)
    assert fork[fork.index("--resume") + 1] == main_session and "--no-session-persistence" not in fork, fork
    assert fork[fork.index("--effort") + 1] == "max"
    # two Claude tasks: no third one, and no "Вместе" (its lead is Claude too); Codex is still free
    rows = [k for row in bot.free_agents(USER) for k in row]
    assert not {"sonnet", "opus_high", "opus_max", "duo"} & set(rows) and "codex_work" in rows, rows
    # the buttons of the second lane are its own: "➕ Вдогонку" there goes to it, not to the first task
    lane_panel = next(x for x in b.log if x.message_id == lane.panel)
    await press("run:more", lane_panel)
    assert lane_panel.text == "➕ Что добавить?" and first_panel.text == "🧠 Opus high", (lane_panel.text, first_panel.text)
    f = await send("дополнение второму")
    assert f.reactions == ["👀"] and lane.follow_ups == ["дополнение второму"] and not current_run().follow_ups
    # a message without a button still goes to the first task
    f = await send("вдогонку первому")
    assert f.reactions == ["👀"] and current_run().follow_ups == ["вдогонку первому"]
    await asyncio.gather(t, t2)
    await idle()
    replies = b.replies()
    assert any(x.startswith("✅ Выполнено · Opus max ②") and "дополнение второму" in x for x in replies), replies
    assert any(x.startswith("✅ Выполнено · Opus high") and "вдогонку первому" in x for x in replies), replies
    assert bot.state[str(USER)]["session"] == main_session, "the second lane leaves the engine's conversation alone"
    notes = bot.state[str(USER)]["lane_notes"]["session"]
    assert len(notes) == 1 and notes[0].startswith("Opus max ②. Задача: SLOW 1 параллельная задача"), notes
    # the engine's next task gets the note once, in the same conversation
    n = len(calls())
    await send("следующая задача")
    await idle()
    nxt = calls()[n]
    assert nxt[nxt.index("--resume") + 1] == main_session and "--fork-session" not in nxt, nxt
    assert "Пока шла эта переписка" in b.replies()[-1] and "Opus max ②" in b.replies()[-1], b.replies()[-1]
    assert not bot.state[str(USER)].get("lane_notes", {}).get("session")
    await send("ещё одна")
    await idle()
    assert "Пока шла эта переписка" not in b.replies()[-1]
    # /btw on the second lane's panel asks its own conversation
    m, t = start("SLOW 1.5 первая")
    await until(lambda: bot.active_runs and b.panel() and current_run().session, what="first")
    await press("run:agents")
    await press("run:pick:sonnet")
    t2 = asyncio.create_task(send("SLOW 1.5 вторая"))
    await until(lambda: (USER, "session#2") in bot.active_runs and bot.active_runs[USER, "session#2"].session
                and bot.active_runs[USER, "session#2"].panel, what="the second lane again")
    lane = bot.active_runs[USER, "session#2"]
    await press("run:btw", next(x for x in b.log if x.message_id == lane.panel))
    n = len(calls())
    await send("что там?")
    await until(lambda: len(calls()) > n, what="the side question started")
    side = calls()[n]
    assert side[side.index("--resume") + 1] == lane.session and "--no-session-persistence" in side, side
    assert b.btw() and b.btw()[-1].startswith("💬 Sonnet · ⏱"), b.texts()
    await asyncio.gather(t, t2)
    await idle()
    assert any(x.startswith("✅ Выполнено · Sonnet ②") for x in b.replies()), b.replies()

    assert not bot.running_tasks and not bot.active_runs and not any(bot.chat_pending.values())
    print("OK")

asyncio.run(asyncio.wait_for(main(), 180))
