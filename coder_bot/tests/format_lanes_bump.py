"""Asked for 26.11.2026: Markdown shown as Telegram's formatting, any model for «👥 Ещё агент» (a second lane of a busy
engine), and the buttons brought back down under the watch scripts' messages. Fake Telegram, Claude and Codex:
python tests/format_lanes_bump.py"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import *
from harness import asyncio, bot, b, ctx, USER, json, TMP, Msg, NS

T = bot.tgformat


def prompts_to_codex():
    path = Path(str(TMP / "calls.jsonl") + ".prompts")
    return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


def codex_calls():
    return [c for c in calls() if c and c[0] == "codex" and c[1] == "exec"]


class Picky(Msg):
    """A chat where Telegram refuses bold: what is sent instead."""
    async def reply_text(self, text, reply_markup=None, **kw):
        if kw.get("parse_mode") == "HTML" and "<b>" in text:
            raise bot.BadRequest("Can't parse entities: unsupported start tag")
        return await super().reply_text(text, reply_markup, **kw)


def formatting():
    assert T.inline("**a** и *b* и `c*d*`") == "<b>a</b> и <i>b</i> и <code>c*d*</code>"
    assert T.inline("a < b & c > d") == "a &lt; b &amp; c &gt; d"
    assert T.inline("snake_case_name, tests/*.py и 2 * 3 * 4") == "snake_case_name, tests/*.py и 2 * 3 * 4"
    # a link's text keeps its code and escaped characters (they used to show as "0")
    assert T.inline("[`f.py`](https://x.io/a_b)") == '<a href="https://x.io/a_b"><code>f.py</code></a>'
    assert T.inline("[a\\_b](https://x.io)") == '<a href="https://x.io">a_b</a>'
    assert T.inline("**[t](https://u.io)**") == '<b><a href="https://u.io">t</a></b>'
    # italics inside bold that end together; stars that cross each other stay stars: Telegram would refuse the message
    assert T.inline("1. **Пункт: *«цитата»***") == "1. <b>Пункт: <i>«цитата»</i></b>"
    assert T.inline("**Требование: *«A»* и запрет *«B»***") == "<b>Требование: <i>«A»</i> и запрет <i>«B»</i></b>"
    assert T.inline("*a **b* c**") == "*a **b* c**"
    assert T.to_html("# Итог\n\n- один\n- **два**\n  - вложенный\n\n1. три\n\n> цитата\n> вторая\n\n```py\nx = 1 < 2\n```\n\n---\nконец") == (
        '<b>Итог</b>\n\n• один\n• <b>два</b>\n   ◦ вложенный\n\n1. три\n\n<blockquote>цитата\nвторая</blockquote>\n\n'
        '<pre><code class="language-py">x = 1 &lt; 2</code></pre>\n\n──────────\nконец')
    # tables: narrow ones stay tables in monospace, short values go a line per row, long ones become cards
    assert T.to_html("| a | b |\n|---|---|\n| 1 | 2 |") == "<pre>a  b\n────\n1  2</pre>"
    assert T.to_html("| Ветка | Метод первый | Метод второй | Шанс |\n|---|---|---|---|\n| v0.2.17 | 1 000–2 000 | 500 | 45% |\n"
                     "| v7 | 300 | 0 | 20% |") == (
        "<b>Ветка · Метод первый · Метод второй · Шанс</b>\nv0.2.17 · 1 000–2 000 · 500 · 45%\nv7 · 300 · 0 · 20%")
    assert T.to_html("| PR | Что там |\n|---|---|\n| [#2303](https://github.com/x/pull/2303) | ответил с упоминанием, мы не "
                     "ответили, коммит 1b155ff68 |") == (
        '<b><a href="https://github.com/x/pull/2303">#2303</a></b>\nЧто там: ответил с упоминанием, мы не ответили, коммит '
        '1b155ff68')
    # folded under a quote: no monospace blocks and no quote in the quote
    assert T.to_html("| a | b |\n|---|---|\n| 1 | 2 |", quoted=True) == "<b>a · b</b>\n1 · 2"
    assert T.to_html("```\nкод\n```\n> цитата", quoted=True) == "<code>код</code>\n&gt; цитата"
    # a long answer: every message within the limit, every tag closed in order
    long = "\n\n".join(f"**Пункт {i}.** " + "слово " * 120 + f"`код_{i}` и [ссылка](https://x.io/{i})" for i in range(30))
    long += "\n\n```\n" + "\n".join(f"строка {i} " + "x" * 50 for i in range(200)) + "\n```"
    parts = T.to_parts(long)
    assert len(parts) > 3 and all(T.visible(h) <= T.LIMIT and T.nested(h) for h, _ in parts), [T.visible(h) for h, _ in parts]
    assert all(h.count("<pre>") == h.count("</pre>") for h, _ in parts)
    text = "\n".join(p for _, p in parts)
    assert "Пункт 29." in text and "строка 199" in text


async def fallbacks():
    fresh()
    markup = bot.InlineKeyboardMarkup([[bot.InlineKeyboardButton("k", callback_data="x")]])
    await bot.reply_parts(Picky(b, "x"), "**жирный** и `код`", markup)
    last = b.log[-1]
    assert last.text == "**жирный** и `код`" and last.parse_mode is None and last.markup is markup, last.text
    await bot.reply_parts(Msg(b, "x"), "*курсив* и `код`")
    assert b.log[-1].text == "<i>курсив</i> и <code>код</code>" and b.log[-1].parse_mode == "HTML", b.log[-1].text
    await bot.reply_folded(Picky(b, "x"), "🧠 Opus max · черновик", "**жирный** <тег>")
    assert b.log[-1].text == "🧠 Opus max · черновик\n<blockquote expandable>**жирный** &lt;тег&gt;</blockquote>", b.log[-1].text


async def look(path=None):
    """One look of the job at the file, and whatever it started."""
    started = []
    app = NS(bot=b, create_task=lambda coro: started.append(asyncio.create_task(coro)))
    await bot.bump_watch(NS(bot=b, application=app))
    await asyncio.gather(*started)
    return started


def alert(text="🔔 Новый комментарий в #2340"):
    """A watch script's message: it goes to the chat past the bot, and says so in the file."""
    m = b.record(text, None, {})
    bot.BUMP_FILE.write_text(str(m.message_id))
    return m


def prompts():
    return [m for m in b.log if m.message_id not in b.deleted and (m.text or "").startswith("👨‍💻 Покодим?")]


async def bump():
    fresh()
    bot.BUMP_FILE = TMP / ".bump"
    bot.bumped = 0
    assert not await look(), "no file yet"
    await bot.send_prompt(b, USER)
    first = bot.chat_state(USER)["prompt_msg"]
    news = alert()
    assert await look()
    now = bot.chat_state(USER)["prompt_msg"]
    assert first in b.deleted and now > news.message_id and prompts()[-1].message_id == now, b.texts()
    assert prompts()[-1].silent and len(prompts()) == 1, "quietly, and only one prompt"
    n = len(b.log)
    assert not await look() and len(b.log) == n, "the same message: nothing more to do"
    bot.bumped = 0
    assert await look() and len(b.log) == n, "the prompt is under it already"
    bot.BUMP_FILE.write_text("garbage")
    assert not await look()

    # Telegram is out of reach: the old prompt stays where it is, the next look brings it down
    news = alert()
    b.fail_sends = 1
    await look()
    assert bot.chat_state(USER)["prompt_msg"] == now and now not in b.deleted and bot.bumped < news.message_id
    await look()
    assert bot.chat_state(USER)["prompt_msg"] > news.message_id and now in b.deleted and len(prompts()) == 1

    # a task takes the prompt away while it is being brought down: the new one goes as well
    news = alert()
    send_message = b.send_message

    async def racing(*a, **k):
        m = await send_message(*a, **k)
        await bot.delete_prompt(b, USER)
        bot.chat_pending[USER] = 1
        return m
    b.send_message = racing
    try:
        await look()
    finally:
        b.send_message = send_message
        bot.chat_pending[USER] = 0
    assert bot.chat_state(USER)["prompt_msg"] is None and not prompts(), b.texts()

    # while a task runs, its buttons come down; the prompt is not shown
    m, t = start("SLOW 1 задача")
    await until(lambda: bot.active_runs and b.panel(), what="the task")
    panel = b.panel()
    news = alert()
    await look()
    assert panel.message_id in b.deleted and b.panel().message_id > news.message_id and not prompts(), b.texts()
    assert b.buttons(b.panel()) == ["⏹ Остановить", "💬 /btw", "➕ Вдогонку", "👥 Ещё агент"]
    await t
    await idle()
    assert len(prompts()) == 1


async def codex_lane():
    """Codex busy: a second Codex task forks its conversation; «➕» there waits for it and goes on in the fork."""
    fresh()
    st = bot.chat_state(USER)
    st["model"], st["mode"] = "codex_work", "continue"
    await send("первая задача")
    main = bot.state[str(USER)]["codex_session"]
    assert main
    m, t = start("CODEX_SLOW 1.5 основная")
    await until(lambda: bot.active_runs and b.panel(), what="Codex at work")
    first_panel = b.panel()
    await press("run:agents", first_panel)
    assert "Astra ultra" in b.buttons(first_panel) and "Opus max" in b.buttons(first_panel), b.buttons(first_panel)
    await press("run:pick:codex_max", first_panel)
    n = len(codex_calls())
    t2 = asyncio.create_task(send("CODEX_SLOW 1 вторая"))
    await until(lambda: (USER, "codex_session#2") in bot.active_runs and bot.active_runs[USER, "codex_session#2"].panel
                and bot.active_runs[USER, "codex_session#2"].session, what="the second lane")
    lane = bot.active_runs[USER, "codex_session#2"]
    fork = next(c for c in codex_calls()[n:] if "fork" in c)
    assert fork[fork.index("fork") + 1] == main and "workspace-write" in fork and fork[fork.index("-m") + 1] == "gpt-6.2-astra"
    assert lane.session != main and lane.title() == "🧠 Astra ultra · gpt-6.2-astra ②", lane.title()
    lane_thread = lane.session
    assert any(p.count("[Это отдельная задача, параллельная основной.") == 1 and "CODEX_SLOW 1 вторая" in p
               for p in prompts_to_codex()), "the fork is told the first task is someone else's"
    # Codex takes nothing while it works: «➕» on the second lane's buttons waits for it, in its own conversation
    lane_panel = next(x for x in b.log if x.message_id == lane.panel)
    await press("run:more", lane_panel)
    assert lane_panel.text == "➕ Что добавить?" and first_panel.text != "➕ Что добавить?"
    t3 = asyncio.create_task(send("добавка второму"))
    await until(lambda: any("В очереди · Astra ultra ②" in x for x in b.texts()), what="queued in the second lane")
    await asyncio.gather(t, t2, t3)
    await idle()
    after = codex_calls()[n:]
    follow = next(c for c in after if "resume" in c and c[c.index("resume") + 1] == lane_thread)
    assert follow[follow.index("-m") + 1] == "gpt-6.2-astra", follow
    assert not [c for c in after if "resume" in c and c[c.index("resume") + 1] == main and "добавка" in str(c)]
    assert prompts_to_codex()[-1].endswith("добавка второму") and "отдельная задача" not in prompts_to_codex()[-1]
    replies = b.replies()
    assert sum(x.startswith("✅ Выполнено · Astra ultra ②") for x in replies) == 2, replies
    assert any(x.startswith("✅ Выполнено · Sol medium") for x in replies), replies
    assert bot.state[str(USER)]["codex_session"] == main, "the engine's conversation is the first task's"
    notes = bot.state[str(USER)]["lane_notes"]["codex_session"]
    assert [x.split(". Задача: ")[1].split("\n")[0] for x in notes] == ["CODEX_SLOW 1 вторая", "добавка второму"], notes
    # the engine's next turn hears what the second lane did, once
    await send("дальше")
    await idle()
    assert "Пока шла эта переписка" in prompts_to_codex()[-1] and "добавка второму" in prompts_to_codex()[-1]
    assert not bot.state[str(USER)]["lane_notes"].get("codex_session")
    resumed = codex_calls()[-1]
    assert resumed[resumed.index("resume") + 1] == main, resumed


async def spare_note():
    """Two agents: the note on what is paused goes above the tasks' buttons, which stay at the bottom."""
    fresh()
    bot.BUMP_FILE = TMP / ".bump"
    bot.bumped = 0
    m, t = start("SLOW 1.2 первая")
    await until(lambda: bot.active_runs and b.panel(), what="the first")
    await press("run:agents")
    await press("run:pick:codex_work")
    t2 = asyncio.create_task(send("CODEX_SLOW 0.6 вторая"))
    await until(lambda: any((x.text or "").startswith("⏸ Пока работают два агента") for x in b.log), what="the note")
    note = next(x for x in b.log if (x.text or "").startswith("⏸ Пока работают два агента"))
    await until(lambda: all(r.panel and r.panel > note.message_id for r in bot.active_runs.values()), what="buttons below")
    await asyncio.gather(t, t2)
    await idle()


async def main():
    (TMP / "calls.jsonl").touch()
    formatting()
    await fallbacks()
    await bump()
    await codex_lane()
    await spare_note()
    assert not bot.running_tasks and not bot.active_runs and not any(bot.chat_pending.values())
    print("OK")


asyncio.run(main())
