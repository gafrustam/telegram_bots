#!/usr/bin/env python3
"""IQ test in Telegram (Russian): 5 domains, adaptive item selection (IRT/CAT), age-normed IQ.

The whole test runs in one message that is edited in place: block intro with a worked example, items with
a time bar, breaks between blocks, the result card. State lives in SQLite (db.py), so a test survives restarts.
Psychometrics: engine.py, irt.py, norms.py; item generators: items/. See METHODOLOGY.md.
"""

import asyncio
import contextlib
import contextvars
import hashlib
import html
import json
import logging
import math
import os
import py_compile
import random
import sys
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from telegram import (BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, Update)
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TelegramError
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler,
                          filters)
from telegram.request import HTTPXRequest

import activity_log
import db
import engine
import norms
import render
from items import digits, folding, matrices, series, verbal

BOT_DIR = Path(__file__).resolve().parent


def load_env(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip("'\""))


load_env(BOT_DIR / ".env")

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0") or 0)
ALLOWED_IDS = {int(x) for x in os.environ.get("ALLOWED_USER_IDS", "").replace(" ", "").split(",") if x}
PUBLIC = not ALLOWED_IDS
RATE_LIMIT = (30, 10.0)
VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")
HTML = ParseMode.HTML

TIME_LIMIT = {"matrices": matrices.TIME_LIMIT, "series": series.TIME_LIMIT, "verbal": verbal.TIME_LIMIT,
              "folding": folding.TIME_LIMIT}
GRACE = 3                 # seconds of network slack after the deadline
ATTEMPT_TTL = 3 * 86400   # an unfinished test can be resumed for 3 days
MODE_NAME = {"full": "Полный тест", "express": "Короткий тест"}
MODE_MIN = {"full": 30, "express": 15}
SPAN_LEAD = 1.5           # "get ready" pause before the first digit
MIN_SHOWN = 0.7           # a digit stays at least this long after Telegram took it, even if it came late

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("iq")

# ---------- runtime ----------

locks: dict[int, asyncio.Lock] = {}
timers: dict[int, asyncio.Task] = {}        # attempt id -> timer task
span_tasks: dict[int, asyncio.Task] = {}    # attempt id -> digit presentation
pending_age: dict[int, str] = {}            # user id -> mode waiting for the age
running = 0                                 # handlers in progress (self-restart waits for 0)


def lock_for(user_id: int) -> asyncio.Lock:
    return locks.setdefault(user_id, asyncio.Lock())


recent: dict[int, deque] = {}


def rate_limited(user_id: int) -> bool:
    limit, window = RATE_LIMIT
    q = recent.setdefault(user_id, deque())
    now = time.monotonic()
    while q and now - q[0] > window:
        q.popleft()
    q.append(now)
    return len(q) > limit


def is_allowed(update: Update) -> bool:
    user, chat = update.effective_user, update.effective_chat
    if not (user and chat and chat.type == "private" and chat.id == user.id):
        return False
    return PUBLIC or user.id in ALLOWED_IDS


def reject(update: Update) -> bool:
    if not is_allowed(update):
        return True
    if rate_limited(update.effective_user.id):
        log.warning("Rate limited %s", update.effective_user.id)
        return True
    return False


# ---------- formatting ----------

def esc(s) -> str:
    return html.escape(str(s))


def fmt_limit(sec: int) -> str:
    m, s = divmod(int(sec), 60)
    if m and s == 30:
        return f"{m},5 мин"
    if m and s:
        return f"{m} мин {s} с"
    return f"{m} мин" if m else f"{s} с"


def fmt_minutes(sec: float) -> str:
    m = max(1, round(sec / 60))
    return f"{m} мин"


def fmt_pct(p: float) -> str:
    if 1 <= p <= 99:
        return f"{p:.0f}%"
    return f"{p:.1f}%".replace(".", ",")


def plural(n: int, one: str, few: str, many: str) -> str:
    n10, n100 = n % 10, n % 100
    if n10 == 1 and n100 != 11:
        return one
    if 2 <= n10 <= 4 and not 12 <= n100 <= 14:
        return few
    return many


def now_vn() -> str:
    return datetime.now(VN_TZ).strftime("%d.%m.%Y %H:%M")


def kb(rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(t, callback_data=d) for t, d in row] for row in rows])


def timer_line(left: float, limit: float) -> str:
    if left <= 10.5:
        return f"⏳ {max(0, math.ceil(left))} с"
    n = max(2, round(limit / 15))
    filled = max(1, min(n, math.ceil(left / limit * n - 1e-9)))
    return "⏱ " + "▰" * filled + "▱" * (n - filled)


# ---------- telegram helpers ----------

_retry_ok = contextvars.ContextVar("retry_ok", default=True)


@contextlib.contextmanager
def no_retry():
    """Telegram calls inside are not repeated: a digit or a timer tick shown late is worse than none."""
    token = _retry_ok.set(False)
    try:
        yield
    finally:
        _retry_ok.reset(token)


class TgRequest(HTTPXRequest):
    """Bot API requests that survive short network failures.

    From this server a Telegram request fails now and then (connection reset, no answer in 5 s); on 01.11.2026
    that broke a test in the middle. Edits, deletions and get/set calls change nothing when repeated, so they
    are retried after any network error; other calls (sends) only if they surely did not reach Telegram,
    otherwise the user could get a message twice.
    """
    PAUSES = (0.5, 2.0)
    REPEATABLE = ("edit", "delete", "get", "set")
    NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)

    async def do_request(self, url: str, method: str, *args, **kwargs):
        name = url.rsplit("/", 1)[-1]          # the API method (the URL itself contains the token)
        for pause in (*self.PAUSES, None):
            try:
                return await super().do_request(url, method, *args, **kwargs)
            except NetworkError as e:
                repeatable = name.startswith(self.REPEATABLE) or isinstance(e.__cause__, self.NOT_SENT)
                if pause is None or not repeatable or not _retry_ok.get():
                    raise
                log.warning("%s: %s, retrying in %.1f s", name, e, pause)
                await asyncio.sleep(pause)


async def ack(q, text: str | None = None) -> None:
    """Answer a button press. If Telegram doesn't take it, go on: only the button's spinner runs longer."""
    try:
        await q.answer(text)
    except TelegramError as e:
        log.info("callback answer: %s", e)


async def delete_msg(bot, chat_id: int, msg_id: int | None) -> None:
    if msg_id:
        try:
            await bot.delete_message(chat_id, msg_id)
        except TelegramError:
            pass


async def present(bot, chat_id: int, st: dict, **kw) -> None:
    """Show a screen in the test message (one retry after Telegram's flood control)."""
    try:
        await _present(bot, chat_id, st, **kw)
    except RetryAfter as e:
        await asyncio.sleep(e.retry_after + 0.5)
        await _present(bot, chat_id, st, **kw)


async def _present(bot, chat_id: int, st: dict, *, photo: bytes | None = None, caption: str | None = None,
                   text: str | None = None, markup=None, new: bool = False) -> None:
    """Edit the test message in place when the kind matches, else replace the message."""
    msg_id, kind = st.get("msg_id"), st.get("msg_kind")
    if photo is not None:
        if msg_id and kind == "photo" and not new:
            try:
                await bot.edit_message_media(chat_id=chat_id, message_id=msg_id, reply_markup=markup,
                                             media=InputMediaPhoto(photo, caption=caption, parse_mode=HTML))
                return
            except RetryAfter:
                raise
            except BadRequest as e:
                if "not modified" in str(e):      # a repeated edit that had already gone through
                    return
                log.info("edit_media failed, resending: %s", e)
        await delete_msg(bot, chat_id, msg_id)
        m = await bot.send_photo(chat_id, photo, caption=caption, parse_mode=HTML, reply_markup=markup)
        st["msg_id"], st["msg_kind"] = m.message_id, "photo"
    else:
        if msg_id and kind == "text" and not new:
            try:
                await bot.edit_message_text(text, chat_id=chat_id, message_id=msg_id, parse_mode=HTML,
                                            reply_markup=markup)
                return
            except RetryAfter:
                raise
            except BadRequest as e:
                if "not modified" in str(e):
                    return
                log.info("edit_text failed, resending: %s", e)
        await delete_msg(bot, chat_id, msg_id)
        m = await bot.send_message(chat_id, text, parse_mode=HTML, reply_markup=markup)
        st["msg_id"], st["msg_kind"] = m.message_id, "text"


async def show(bot, chat_id: int, att_id: int, st: dict, **kw) -> None:
    """Save the step, then show it: if Telegram fails on the way, the saved state still matches the recorded
    answers, and the test is shown again from it (guarded)."""
    db.save_state(att_id, st)
    await present(bot, chat_id, st, **kw)
    db.save_state(att_id, st)


async def flash(bot, chat_id: int, text: str, seconds: float = 3.0, also_delete: int | None = None) -> None:
    """A short notice that disappears (with the user's message it answers)."""
    try:
        m = await bot.send_message(chat_id, text)
    except TelegramError:
        return

    async def later():
        await asyncio.sleep(seconds)
        await delete_msg(bot, chat_id, m.message_id)
        await delete_msg(bot, chat_id, also_delete)

    asyncio.create_task(later())


# ---------- rendering ----------

def render_item(item: dict, reveal: bool = False, chosen: int | None = None) -> bytes:
    dom = item["domain"]
    if dom == "matrices":
        return matrices.render(matrices.from_json(item), reveal=item["correct"] if reveal else None, chosen=chosen)
    if dom == "folding":
        return folding.render(item, reveal=item["correct"] if reveal else None, chosen=chosen)
    if dom == "series":
        return series.render(item, reveal=reveal)
    if dom == "verbal":
        return verbal.render(item, reveal=reveal)
    raise ValueError(dom)


async def rendered(item, reveal=False, chosen=None) -> bytes:
    return await asyncio.to_thread(render_item, item, reveal, chosen)


# ---------- texts ----------

WELCOME = ("🧠 <b>Тест интеллекта</b>\n\n"
           "Пять блоков: логика, числа, слова, пространство, память. Задания подбираются под ваш уровень, "
           "результат — IQ относительно ровесников и профиль способностей.")

RULES = ("<b>Перед началом</b>\n\n"
         "⏱ Около {minutes} минут, перерыв — между блоками\n"
         "🚫 Без калькулятора, записей и подсказок\n"
         "🎯 Не знаете ответ — выбирайте наугад, ошибки не штрафуются\n"
         "🔕 Уведомления лучше выключить")

INTRO = {
    "matrices": "Какая фигура должна стоять на месте «?». Закономерности идут по строкам.",
    "series": "Какое число следующее? Напишите его в чат.",
    "verbal": "Три вида заданий: слово, ближайшее по смыслу, аналогия и лишнее слово.",
    "folding": "Лист складывают по стрелкам и прокалывают. Каким он станет, если его развернуть?",
    "digits": "Цифры появятся по одной. Запомните их и напишите в обратном порядке: 3 7 1 → 173.",
}

ABOUT = (
    "ℹ️ <b>Как устроен тест</b>\n\n"
    "• <b>Пять способностей</b> из модели Кеттелла–Хорна–Кэрролла, на которой построены WAIS и Стэнфорд–Бине: "
    "логика (матрицы), числовые ряды, словарь и аналогии, пространственное мышление (сгибание листа), "
    "рабочая память (цифры в обратном порядке).\n"
    "• <b>Задания генерируются</b> по правилам, сложность каждого задаёт модель IRT. Ответ на матрицу нельзя "
    "угадать по вариантам, а у числового ряда ровно одно простое продолжение — это проверяет программа.\n"
    "• <b>Тест адаптивный</b>: каждое следующее задание подбирается под текущую оценку, поэтому он короче "
    "обычного при той же точности.\n"
    "• <b>IQ</b> — общий балл по всем блокам: 100 — средний уровень ровесников, 15 — стандартное отклонение. "
    "Рядом — 90%-й интервал, в котором с вероятностью 90% лежит ваш истинный результат: "
    "у полного теста около ±7, у короткого около ±10.\n"
    "• <b>Нормы предварительные</b>: сложности заданий и возрастные поправки взяты из опубликованных "
    "исследований и будут уточняться по накопленным ответам.\n\n"
    "Это оценка способностей, а не клинический диагноз. На результат влияют усталость, спешка, "
    "маленький экран и родной язык."
)

DOMAIN_NOTE = {
    "matrices": "закономерности в новых задачах",
    "series": "числовые закономерности",
    "verbal": "словарный запас и смысловые связи",
    "folding": "мысленные преобразования фигур",
    "digits": "удержание и переработка информации",
}


# ---------- menu ----------

async def send_menu(bot, user_id: int) -> None:
    user = db.get_user(user_id)
    if user and user["menu_msg"]:
        await delete_msg(bot, user_id, user["menu_msg"])
    rows = [[(f"▶️ Полный тест · {MODE_MIN['full']} мин", "m:full")],
            [(f"⚡️ Короткий · {MODE_MIN['express']} мин", "m:express")]]
    if db.finished_attempts(user_id, 1):
        rows.append([("📊 Мои результаты", "m:hist"), ("ℹ️ Как устроен", "m:about")])
    else:
        rows.append([("ℹ️ Как устроен тест", "m:about")])
    m = await bot.send_message(user_id, WELCOME, parse_mode=HTML, reply_markup=kb(rows))
    db.set_menu_msg(user_id, m.message_id)


async def clear_menu(bot, user_id: int) -> None:
    user = db.get_user(user_id)
    if user and user["menu_msg"]:
        await delete_msg(bot, user_id, user["menu_msg"])
        db.set_menu_msg(user_id, None)


async def send_resume(bot, user_id: int, att) -> None:
    st = engine_state(att)
    total = len(engine.plan(st))
    block = min(st["block"] + 1, total)
    text = (f"⏸ <b>Тест не закончен</b>\n{MODE_NAME[att['mode']]} · блок {block} из {total} · "
            f"осталось ~{engine.remaining_minutes(st)} мин")
    user = db.get_user(user_id)
    if user and user["menu_msg"]:
        await delete_msg(bot, user_id, user["menu_msg"])
    m = await bot.send_message(user_id, text, parse_mode=HTML,
                               reply_markup=kb([[("▶️ Продолжить", f"z:{att['id']}"), ("🗑 Заново", f"y:{att['id']}")]]))
    db.set_menu_msg(user_id, m.message_id)


def engine_state(att) -> dict:
    return json.loads(att["state"])


# ---------- starting a test ----------

async def ask_age(bot, user_id: int, mode: str) -> None:
    pending_age[user_id] = mode
    await clear_menu(bot, user_id)
    m = await bot.send_message(user_id, "🎂 Сколько вам полных лет? Напишите число.\n"
                                        "IQ считается относительно ровесников.")
    db.set_menu_msg(user_id, m.message_id)


async def start_attempt(bot, user_id: int, mode: str, age: int) -> None:
    await clear_menu(bot, user_id)
    seed = random.SystemRandom().randrange(1, 2 ** 31)
    st = engine.new_state(mode, age, seed, db.seen_verbal(user_id))
    st.update({"phase": "rules", "ui": 1, "active_s": 0.0})
    att_id = db.create_attempt(user_id, mode, age, st)
    activity_log.event(f"▶️ {user_id}: {MODE_NAME[mode].lower()} #{att_id}, возраст {age}")
    await show(bot, user_id, att_id, st, text=RULES.format(minutes=MODE_MIN[mode]),
               markup=kb([[("▶️ Начать", f"r:{att_id}:{st['ui']}")]]))


# ---------- blocks ----------

def block_header(st: dict) -> str:
    dom, n = engine.current(st)
    total = len(engine.plan(st))
    d = engine.DOMAINS[dom]
    return f"<b>Блок {st['block'] + 1} из {total} · {d['emoji']} {d['block']}</b>"


def choice_markup(item: dict, prefix: str) -> InlineKeyboardMarkup:
    dom = item["domain"]
    if dom == "matrices":
        return kb([[(str(i + 1), f"{prefix}:{i}") for i in range(4)], [(str(i + 1), f"{prefix}:{i}") for i in range(4, 8)]])
    if dom == "folding":
        return kb([[(str(i + 1), f"{prefix}:{i}") for i in range(5)]])
    if dom == "verbal":
        return kb([[(opt, f"{prefix}:{i}")] for i, opt in enumerate(item["options"])])
    raise ValueError(dom)


async def begin_block(bot, user_id: int, att_id: int, st: dict, new: bool = False) -> None:
    """Intro of the current block with a worked example (not scored)."""
    dom, n = engine.current(st)
    st["ui"] += 1
    st["phase"] = "intro"
    st["practice"] = True
    item = engine.make_practice(st, dom)
    st["item"] = item
    head = f"{block_header(st)}\n{INTRO[dom]}"
    ui = st["ui"]
    if dom == "digits":
        await show(bot, user_id, att_id, st, text=f"{head}\n\nСначала пример.", new=new,
                   markup=kb([[("▶️ Показать пример", f"sp:{att_id}:{ui}")]]))
    elif dom == "series":
        await show(bot, user_id, att_id, st, photo=await rendered(item), new=new,
                   caption=f"{head}\n\nСначала пример ✍️",
                   markup=kb([[("⏭ Пропустить пример", f"p:{att_id}:{ui}:s")]]))
    else:
        await show(bot, user_id, att_id, st, photo=await rendered(item), new=new,
                   caption=f"{head}\n\nСначала пример, без времени.",
                   markup=choice_markup(item, f"p:{att_id}:{ui}"))


def block_plan_line(st: dict) -> str:
    dom, n = engine.current(st)
    if dom == "digits":
        return f"Дальше — {n} {plural(n, 'попытка', 'попытки', 'попыток')}, длина подстраивается под вас."
    return (f"Дальше — {n} {plural(n, 'задание', 'задания', 'заданий')}, на каждое ⏱ {fmt_limit(TIME_LIMIT[dom])}. "
            f"Сложность подстраивается под вас.")


async def practice_feedback(bot, user_id: int, att_id: int, st: dict, correct: bool | None, chosen: int | None,
                            given: str | None = None) -> None:
    item = st["item"]
    dom = item["domain"]
    mod = engine.DOMAINS[dom]["module"]
    if correct is None:
        head = "⏭ Пример пропущен."
    elif correct:
        head = "✅ Верно!"
    elif dom in ("matrices", "folding"):
        head = f"❌ Правильный ответ — {item['correct'] + 1}."
    elif dom == "verbal":
        head = f"❌ Правильный ответ — «{esc(item['options'][item['correct']])}»."
    else:
        head = "❌ Не совсем."
    expl = esc(mod.explain(item)) if correct is not None or dom in ("series", "digits") else ""
    st["ui"] += 1
    st["phase"] = "practice_fb"
    body = f"{block_header(st)}\n\n{head} {expl}\n\n{block_plan_line(st)}"
    markup = kb([[("▶️ Начать", f"b:{att_id}:{st['ui']}")]])
    if dom == "digits":
        await show(bot, user_id, att_id, st, text=body, markup=markup)
    else:
        await show(bot, user_id, att_id, st, photo=await rendered(item, reveal=True, chosen=chosen), caption=body,
                   markup=markup)


# ---------- items ----------

def item_caption(st: dict, left: float) -> str:
    dom, n = engine.current(st)
    k = st["n"].get(dom, 0) + 1
    line = f"{k} из {n}   {timer_line(left, st['limit'])}"
    if dom == "series":
        line += "\n✍️ Напишите число"
    return line


def item_markup(st: dict, att_id: int) -> InlineKeyboardMarkup:
    item = st["item"]
    prefix = f"a:{att_id}:{st['ui']}"
    if item["domain"] == "series":
        return kb([[("⏭ Не знаю", f"{prefix}:x")]])
    if item["domain"] == "digits":
        return kb([[("⏭ Не помню", f"{prefix}:x")]])
    return choice_markup(item, prefix)


def start_clock(st: dict) -> None:
    st["shown_at"] = time.time()
    st["deadline"] = st["shown_at"] + st["limit"]


async def show_next_item(bot, user_id: int, att_id: int, st: dict, new: bool = False) -> None:
    dom, n = engine.current(st)
    if dom == "digits":
        await start_span(bot, user_id, att_id, st, practice=False)
        return
    item = await asyncio.to_thread(engine.make_item, st, dom)
    png = await rendered(item)
    st["ui"] += 1
    st.update({"item": item, "practice": False, "phase": "item", "limit": TIME_LIMIT[dom]})
    start_clock(st)       # a deadline is saved even if the upload never ends
    await show(bot, user_id, att_id, st, photo=png, caption=item_caption(st, st["limit"]),
               markup=item_markup(st, att_id), new=new)
    start_clock(st)       # the time counts from when the item is on screen
    db.save_state(att_id, st)
    arm_timer(bot, user_id, att_id, st)


async def resend_item(bot, user_id: int, att_id: int, st: dict) -> None:
    """Show the current item again as a new message (same deadline)."""
    left = st["deadline"] - time.time()
    if left <= 1:
        await on_timeout(bot, user_id, att_id, st, new=True)
        return
    st["ui"] += 1
    await show(bot, user_id, att_id, st, photo=await rendered(st["item"]), caption=item_caption(st, left),
               markup=item_markup(st, att_id), new=True)
    arm_timer(bot, user_id, att_id, st)


async def answer_item(bot, user_id: int, att_id: int, st: dict, correct: bool, answer: str | None,
                      timed_out: bool = False, at: float | None = None) -> None:
    """Record the answer (`at` — when it arrived) together with the state that counts it, before anything
    is shown: a Telegram failure afterwards can't lose the answer or let the item be answered twice."""
    item = st["item"]
    dom = item["domain"]
    at = at or time.time()
    rt = max(0.0, at - st.get("shown_at", at))
    st["active_s"] = st.get("active_s", 0.0) + min(rt, st.get("limit", rt))
    idx = st["n"].get(dom, 0)
    engine.record(st, dom, item, correct)
    st["ui"] += 1               # the item's buttons are dead from now on
    st["phase"] = "answered"    # until the next step is on screen
    db.add_response(att_id, user_id, dom, idx, False, item, answer, correct, timed_out, int(rt * 1000), state=st)
    cancel_timer(att_id)


async def after_answer(bot, user_id: int, att_id: int, st: dict) -> None:
    if engine.block_done(st):
        await finish_block(bot, user_id, att_id, st)
    else:
        await show_next_item(bot, user_id, att_id, st)


async def on_timeout(bot, user_id: int, att_id: int, st: dict, new: bool = False) -> None:
    item = st["item"]
    await answer_item(bot, user_id, att_id, st, False, None, timed_out=True)
    st["ui"] += 1
    st["phase"] = "timeout"
    markup = kb([[("▶️ Дальше", f"n:{att_id}:{st['ui']}")]])
    text = "⌛️ Время вышло — задание засчитано как неверное.\nСледующее начнётся, когда нажмёте «Дальше»."
    if item["domain"] == "digits":
        await show(bot, user_id, att_id, st, text=text, markup=markup, new=new)
    else:
        await show(bot, user_id, att_id, st, photo=await rendered(item), caption=text, markup=markup, new=new)


# ---------- timers ----------

def cancel_timer(att_id: int) -> None:
    t = timers.pop(att_id, None)
    if t and t is not asyncio.current_task():
        t.cancel()


def arm_timer(bot, user_id: int, att_id: int, st: dict) -> None:
    cancel_timer(att_id)
    timers[att_id] = asyncio.create_task(timer_loop(bot, user_id, att_id, st["ui"], st["deadline"], st["limit"]))


def next_tick(left: float, limit: float) -> float:
    """Remaining time at which the bar changes next (15-second steps, then at 10 s)."""
    n = max(2, round(limit / 15))
    step = limit / n
    marks = [k * step for k in range(1, n)] + [10.0]
    below = [m for m in marks if m < left - 0.5]
    return max(below) if below else 0.0


async def timer_loop(bot, user_id: int, att_id: int, ui: int, deadline: float, limit: float) -> None:
    try:
        while True:
            left = deadline - time.time()
            mark = next_tick(left, limit)
            await asyncio.sleep(max(0.0, left - mark) if mark > 0 else max(0.0, left + GRACE))
            async with lock_for(user_id):
                att = db.get_attempt(att_id, user_id)
                if not att or att["status"] != "active":
                    return
                st = engine_state(att)
                if st.get("ui") != ui or st.get("phase") not in ("item", "span_input"):
                    return
                left = deadline - time.time()
                if left <= -GRACE + 0.5:
                    timers.pop(att_id, None)
                    await guarded(bot, user_id, att_id, on_timeout(bot, user_id, att_id, st))
                    return
                await update_timer(bot, user_id, att_id, st, left)
    except asyncio.CancelledError:
        pass
    except TelegramError as e:
        log.warning("timer %s: %s", att_id, e)


async def update_timer(bot, user_id: int, att_id: int, st: dict, left: float) -> None:
    """Redraw the time bar. A tick that fails is skipped: the next one comes soon."""
    try:
        with no_retry():
            if st["phase"] == "span_input":
                await bot.edit_message_text(span_prompt(st, left), chat_id=user_id, message_id=st["msg_id"],
                                            parse_mode=HTML, reply_markup=item_markup(st, att_id))
            else:
                await bot.edit_message_caption(chat_id=user_id, message_id=st["msg_id"],
                                               caption=item_caption(st, left), parse_mode=HTML,
                                               reply_markup=item_markup(st, att_id))
    except RetryAfter as e:
        await asyncio.sleep(e.retry_after)
    except BadRequest as e:
        if "not modified" not in str(e):
            log.info("timer edit: %s", e)
    except NetworkError as e:
        log.info("timer edit: %s", e)


# ---------- digit span ----------

def span_prompt(st: dict, left: float) -> str:
    if st.get("practice"):
        return "✍️ Напишите цифры в обратном порядке"
    dom, n = engine.current(st)
    k = st["n"].get(dom, 0) + 1
    return f"{k} из {n}   {timer_line(left, st['limit'])}\n✍️ Напишите цифры в обратном порядке"


async def start_span(bot, user_id: int, att_id: int, st: dict, practice: bool) -> None:
    if practice:
        item = st["item"]
    else:
        item = await asyncio.to_thread(engine.make_item, st, "digits")
        st["item"] = item
    st["practice"] = practice
    st["ui"] += 1
    st["phase"] = "span_show"
    st["limit"] = digits.response_limit(item["length"])
    await show(bot, user_id, att_id, st, text="👀 Приготовьтесь…")
    span_tasks[att_id] = asyncio.create_task(run_span(bot, user_id, att_id, st["ui"], st["msg_id"], item["seq"]))


def span_dots(k: int) -> InlineKeyboardMarkup:
    """A dot per digit shown so far, under the digit: when Telegram delivers the next digit late and one
    stays on screen twice as long, it still reads as one digit, not two of the same."""
    return kb([[(" ".join("●" * k), "dots")]])


async def show_digits(bot, user_id: int, msg_id: int, seq: str) -> str | None:
    """Show the digits one by one, a second each; if Telegram takes a digit late, the next one waits so that
    every digit stays on screen at least MIN_SHOWN. Returns why the trial doesn't count, or None."""
    loop = asyncio.get_running_loop()
    due = loop.time() + SPAN_LEAD
    slowest = 0.0
    try:
        with no_retry():      # a digit shown late would break the timing: better void the trial
            for i, ch in enumerate(seq):
                await asyncio.sleep(max(0.0, due - loop.time()))
                sent = loop.time()
                await bot.edit_message_text(digits.EMOJI[ch], chat_id=user_id, message_id=msg_id,
                                            reply_markup=span_dots(i + 1))
                done = loop.time()
                slowest = max(slowest, done - sent)
                due = max(sent + digits.SHOW_SECONDS, done + MIN_SHOWN)
        await asyncio.sleep(max(0.0, due - loop.time()))
        log.info("span %s: %d digits, slowest edit %.2f s", user_id, len(seq), slowest)
        return None
    except RetryAfter as e:
        log.warning("span flood control: %s", e)
        await asyncio.sleep(e.retry_after + 1)
        return "⚠️ Telegram задержал показ цифр — эта попытка не считается."
    except TelegramError as e:
        log.warning("span: %s", e)
        return "⚠️ Показ цифр прервался — эта попытка не считается."


async def run_span(bot, user_id: int, att_id: int, ui: int, msg_id: int, seq: str) -> None:
    try:
        void = await show_digits(bot, user_id, msg_id, seq)
        async with lock_for(user_id):
            att = db.get_attempt(att_id, user_id)
            if not att or att["status"] != "active":
                return
            st = engine_state(att)
            if st.get("ui") != ui or st.get("phase") != "span_show":
                return
            step = pause(bot, user_id, att_id, st, void) if void else ask_span(bot, user_id, att_id, st)
            await guarded(bot, user_id, att_id, step)
    except TelegramError as e:      # not even the pause got through: /start brings the test back
        log.warning("span %s: %s", att_id, e)
    finally:
        span_tasks.pop(att_id, None)


async def ask_span(bot, user_id: int, att_id: int, st: dict) -> None:
    """The digits are over: ask for them in reverse, the response time starts."""
    st["ui"] += 1
    st["phase"] = "span_input"
    start_clock(st)
    if st["practice"]:
        markup = kb([[("⏭ Не помню", f"p:{att_id}:{st['ui']}:s")]])
    else:
        markup = item_markup(st, att_id)
    await show(bot, user_id, att_id, st, text=span_prompt(st, st["limit"]), markup=markup)
    if not st["practice"]:
        arm_timer(bot, user_id, att_id, st)


async def pause(bot, user_id: int, att_id: int, st: dict, text: str, new: bool = False) -> None:
    st["ui"] += 1
    st["phase"] = "paused"
    await show(bot, user_id, att_id, st, text=text, markup=kb([[("▶️ Продолжить", f"n:{att_id}:{st['ui']}")]]),
               new=new)


async def span_answer(bot, user_id: int, att_id: int, st: dict, text: str | None,
                      at: float | None = None) -> None:
    item = st["item"]
    if text is None:
        ok, given = False, None
    else:
        ok, given = digits.check(item, text)
        if given is None:
            return
    if st["practice"]:
        await practice_feedback(bot, user_id, att_id, st, ok if text is not None else None, None)
        return
    await answer_item(bot, user_id, att_id, st, ok, given, at=at)
    if engine.block_done(st):
        await finish_block(bot, user_id, att_id, st)
    else:
        await start_span(bot, user_id, att_id, st, practice=False)


# ---------- between blocks and the end ----------

async def finish_block(bot, user_id: int, att_id: int, st: dict) -> None:
    engine.next_block(st)
    if engine.finished(st):
        await finish_test(bot, user_id, att_id, st)
        return
    await show_between(bot, user_id, att_id, st)


async def show_between(bot, user_id: int, att_id: int, st: dict, new: bool = False) -> None:
    total = len(engine.plan(st))
    dom, n = engine.current(st)
    d = engine.DOMAINS[dom]
    st["ui"] += 1
    st["phase"] = "between"
    text = (f"✅ Блок {st['block']} из {total} пройден\n\n"
            f"Дальше: {d['emoji']} <b>{d['block']}</b> · {n} {plural(n, 'задание', 'задания', 'заданий')}\n"
            f"Осталось ~{engine.remaining_minutes(st)} мин. Можно передохнуть.")
    ui = st["ui"]
    rows = [[("▶️ Дальше", f"c:{att_id}:{ui}")], [("⏹ Закончить сейчас", f"e:{att_id}:{ui}")]]
    await show(bot, user_id, att_id, st, text=text, markup=kb(rows), new=new)


def result_rows(est: dict) -> list[tuple[str, int, int, int]]:
    rows = []
    for dom in est["tested"]:
        r = est["domains"][dom]
        rows.append((engine.DOMAINS[dom]["ability"], engine.round_iq(r["iq"]), engine.round_iq(r["iq"] - r["half"]),
                     engine.round_iq(r["iq"] + r["half"])))
    return rows


def result_caption(est: dict, mode: str, attempt_no: int) -> str:
    iq, lo, hi = (engine.round_iq(est[k]) for k in ("iq", "lo", "hi"))
    p = est["percentile"]
    share = f"Выше, чем у {fmt_pct(p)} ровесников" if p >= 50 else f"У {fmt_pct(100 - p)} ровесников результат выше"
    lines = [f"<b>IQ {iq}</b> · {est['level']}", share, f"90%-й интервал: {lo}–{hi}"]
    if not est["complete"]:
        lines.append("\n⚠️ Тест пройден не полностью — поэтому интервал шире.")
    if attempt_no > 1:
        lines.append("\n🔁 При повторном прохождении результат обычно на несколько баллов выше.")
    return "\n".join(lines)


async def finish_test(bot, user_id: int, att_id: int, st: dict, early: bool = False) -> None:
    cancel_timer(att_id)
    est = await asyncio.to_thread(engine.estimate, st)
    iq, lo, hi = (engine.round_iq(est[k]) for k in ("iq", "lo", "hi"))
    att = db.get_attempt(att_id, user_id)
    mode = att["mode"]
    minutes = max(1, round(st.get("active_s", 0) / 60))
    result = {"iq": est["iq"], "lo": est["lo"], "hi": est["hi"], "percentile": est["percentile"],
              "level": est["level"], "domains": est["domains"], "tested": est["tested"],
              "complete": est["complete"], "g": est["g"], "age": st["age"], "minutes": minutes,
              "items": sum(st["n"].values())}
    st["phase"] = "done"
    st["ui"] += 1
    db.finish_attempt(att_id, st, result)
    db.add_seen_verbal(user_id, [k for k in st["keys"].get("verbal", [])])
    n_items = result["items"]
    activity_log.event(f"🏁 {user_id}: IQ {iq} [{lo}–{hi}] #{att_id} {MODE_NAME[mode].lower()}, "
                       f"{n_items} {plural(n_items, 'задание', 'задания', 'заданий')}, {minutes} мин"
                       f"{' (досрочно)' if early else ''}")
    await delete_msg(bot, user_id, st.get("msg_id"))
    await send_result(bot, user_id, att_id, result, mode, att["attempt_no"], att["finished_at"] or time.time())


async def send_result(bot, user_id: int, att_id: int, result: dict, mode: str, attempt_no: int,
                      finished_at: float, details_button: bool = True) -> None:
    est = dict(result)
    date = datetime.fromtimestamp(finished_at, VN_TZ).strftime("%d.%m.%Y")
    footer = f"{MODE_NAME[mode]} · {date} · возраст {result['age']}"
    iq, lo, hi = (engine.round_iq(est[k]) for k in ("iq", "lo", "hi"))
    png = await asyncio.to_thread(render.result_card, iq, lo, hi, est["percentile"], est["level"], result_rows(est),
                                  footer)
    rows = []
    if details_button:
        rows.append([("📋 Подробнее", f"d:{att_id}")])
    rows.append([("🔁 Пройти снова", "m:again")])
    await bot.send_photo(user_id, png, caption=result_caption(est, mode, attempt_no), parse_mode=HTML,
                         reply_markup=kb(rows))


def details_text(result: dict) -> str:
    iq = result["iq"]
    lines = ["<b>Профиль способностей</b>"]
    for dom in result["tested"]:
        r = result["domains"][dom]
        d = engine.DOMAINS[dom]
        lines.append(f"{d['emoji']} {d['ability']} — <b>{engine.round_iq(r['iq'])}</b> "
                     f"({engine.round_iq(r['iq'] - r['half'])}–{engine.round_iq(r['iq'] + r['half'])})\n"
                     f"<i>{DOMAIN_NOTE[dom]}</i>")
    diffs = sorted(((result["domains"][d]["iq"] - iq, d) for d in result["tested"]), reverse=True)
    notes = []
    if len(diffs) >= 3:
        if diffs[0][0] >= 10:
            notes.append(f"💪 Сильная сторона — {engine.DOMAINS[diffs[0][1]]['ability'].lower()}")
        if diffs[-1][0] <= -10:
            notes.append(f"🌱 Слабее остальных — {engine.DOMAINS[diffs[-1][1]]['ability'].lower()}")
    if notes:
        lines.append("\n" + "\n".join(notes))
    if len(result["tested"]) >= 2:
        lines.append("\nРазница между способностями меньше 10–15 баллов обычно случайна.")
    lines.append(f"\n⏱ {result['minutes']} мин · {result['items']} "
                 f"{plural(result['items'], 'задание', 'задания', 'заданий')} · возраст {result['age']}")
    return "\n".join(lines)


# ---------- handlers: commands ----------

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if reject(update):
        return
    user = update.effective_user
    bot = context.bot
    try:
        await update.message.delete()
    except TelegramError:
        pass
    async with lock_for(user.id):
        new = db.get_user(user.id) is None
        db.touch_user(user.id, user.username, user.first_name)
        if new:
            activity_log.event(f"👤 новый пользователь {user.id} (@{user.username or '—'}, {user.first_name or ''})")
        pending_age.pop(user.id, None)
        att = db.active_attempt(user.id)
        if att and time.time() - att["started_at"] < ATTEMPT_TTL:
            await send_resume(bot, user.id, att)
        else:
            if att:
                db.drop_attempt(att["id"])
            await send_menu(bot, user.id)


async def cmd_results(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if reject(update):
        return
    try:
        await update.message.delete()
    except TelegramError:
        pass
    db.touch_user(update.effective_user.id, update.effective_user.username, update.effective_user.first_name)
    await show_history(context.bot, update.effective_user.id)


async def cmd_about(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if reject(update):
        return
    try:
        await update.message.delete()
    except TelegramError:
        pass
    await context.bot.send_message(update.effective_user.id, ABOUT, parse_mode=HTML,
                                   reply_markup=kb([[("▶️ Пройти тест", "m:again")]]))


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update) or update.effective_user.id != ADMIN_ID:
        return
    s = db.stats()
    lines = [f"👥 Пользователей: {s['users']} (за сутки {s['users_day']})",
             f"▶️ Начато тестов: {s['started']}, сейчас идёт: {s['active']}",
             f"🏁 Закончено: {s['done']} (за сутки {s['done_day']})",
             f"📝 Ответов: {s['responses']}"]
    for r in db.domain_stats():
        lines.append(f"  {engine.DOMAINS.get(r['domain'], {}).get('emoji', '')} {r['domain']}: n={r['n']}, "
                     f"верно {r['acc'] * 100:.0f}%, средняя b={r['mean_b']:+.2f}")
    await update.message.reply_text("\n".join(lines))


async def show_history(bot, user_id: int) -> None:
    rows = db.finished_attempts(user_id, 15)
    if not rows:
        await bot.send_message(user_id, "Пока нет результатов.", reply_markup=kb([[("▶️ Пройти тест", "m:again")]]))
        return
    lines = ["📊 <b>Ваши результаты</b>\n"]
    for r in rows:
        res = json.loads(r["result"])
        date = datetime.fromtimestamp(r["finished_at"], VN_TZ).strftime("%d.%m.%Y")
        mark = "" if res.get("complete", True) else " · не полностью"
        lines.append(f"{date} · {MODE_NAME[r['mode']].split()[0].lower()}{mark} · "
                     f"<b>IQ {engine.round_iq(res['iq'])}</b> ({engine.round_iq(res['lo'])}–{engine.round_iq(res['hi'])})")
    await bot.send_message(user_id, "\n".join(lines), parse_mode=HTML,
                           reply_markup=kb([[("🖼 Последняя карточка", "d:last")], [("▶️ Пройти тест", "m:again")]]))


# ---------- handlers: buttons ----------

async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    global running
    q = update.callback_query
    if reject(update):
        return
    at = time.time()          # an answer counts from its arrival, not from when the user's lock is free
    user_id = update.effective_user.id
    bot = context.bot
    parts = (q.data or "").split(":")
    kind = parts[0]
    running += 1
    try:
        async with lock_for(user_id):
            db.touch_user(user_id, update.effective_user.username, update.effective_user.first_name)
            if kind == "m":
                await ack(q)
                await on_menu(bot, user_id, parts[1], q)
                return
            if kind == "d":
                await ack(q)
                await on_details(bot, user_id, parts[1], q)
                return
            try:
                att_id = int(parts[1])
            except (IndexError, ValueError):
                await ack(q)
                return
            att = db.get_attempt(att_id, user_id)
            if kind in ("z", "y"):
                await ack(q)
                await on_resume(bot, user_id, att, kind == "z", q)
                return
            if not att or att["status"] != "active":
                await ack(q, "Этот тест уже закрыт")
                return
            st = engine_state(att)
            ui = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else -1
            if ui != st.get("ui"):
                await ack(q, "Это сообщение устарело")
                return
            await ack(q)
            await guarded(bot, user_id, att_id,
                          dispatch(bot, user_id, att_id, st, kind, parts[3] if len(parts) > 3 else None, at))
    finally:
        running -= 1


async def dispatch(bot, user_id: int, att_id: int, st: dict, kind: str, arg: str | None, at: float) -> None:
    phase = st.get("phase")
    if kind == "r" and phase == "rules":
        await begin_block(bot, user_id, att_id, st)
    elif kind == "sp" and phase == "intro":
        await start_span(bot, user_id, att_id, st, practice=True)
    elif kind == "p" and phase in ("intro", "span_input") and st.get("practice"):
        if arg == "s":
            await practice_feedback(bot, user_id, att_id, st, None, None)
        else:
            k = int(arg)
            await practice_feedback(bot, user_id, att_id, st, k == st["item"]["correct"], k)
    elif kind == "b" and phase == "practice_fb":
        await show_next_item(bot, user_id, att_id, st)
    elif kind == "a" and phase in ("item", "span_input") and not st.get("practice"):
        item = st["item"]
        if at > st["deadline"] + GRACE:
            cancel_timer(att_id)
            await on_timeout(bot, user_id, att_id, st)
            return
        if arg == "x":
            if item["domain"] == "digits":
                await span_answer(bot, user_id, att_id, st, None, at)
                return
            await answer_item(bot, user_id, att_id, st, False, "x", at=at)
        else:
            k = int(arg)
            await answer_item(bot, user_id, att_id, st, k == item["correct"], str(k), at=at)
        await after_answer(bot, user_id, att_id, st)
    elif kind == "n" and phase in ("timeout", "paused"):
        if engine.block_done(st):
            await finish_block(bot, user_id, att_id, st)
        elif st.get("practice") or st.get("item") is None:
            await begin_block(bot, user_id, att_id, st)
        else:
            await show_next_item(bot, user_id, att_id, st)
    elif kind == "c" and phase == "between":
        await begin_block(bot, user_id, att_id, st)
    elif kind == "e" and phase == "between":
        await finish_test(bot, user_id, att_id, st, early=True)


async def on_menu(bot, user_id: int, action: str, q) -> None:
    if action in ("full", "express"):
        att = db.active_attempt(user_id)
        if att:
            await send_resume(bot, user_id, att)
            return
        age = db.current_age(db.get_user(user_id))
        if age is None:
            await ask_age(bot, user_id, action)
        else:
            await start_attempt(bot, user_id, action, age)
    elif action == "about":
        await bot.send_message(user_id, ABOUT, parse_mode=HTML)
    elif action == "hist":
        await show_history(bot, user_id)
    elif action == "again":
        att = db.active_attempt(user_id)
        if att:
            await send_resume(bot, user_id, att)
        else:
            await send_menu(bot, user_id)


async def on_details(bot, user_id: int, arg: str, q) -> None:
    if arg == "last":
        rows = db.finished_attempts(user_id, 1)
        if rows:
            r = rows[0]
            await send_result(bot, user_id, r["id"], json.loads(r["result"]), r["mode"], r["attempt_no"],
                              r["finished_at"])
        return
    att = db.get_attempt(int(arg), user_id) if arg.isdigit() else None
    if not att or att["status"] != "done":
        return
    result = json.loads(att["result"])
    try:
        await q.edit_message_reply_markup(reply_markup=kb([[("🔁 Пройти снова", "m:again")]]))
    except TelegramError:
        pass
    await bot.send_message(user_id, details_text(result), parse_mode=HTML)


async def on_resume(bot, user_id: int, att, go: bool, q) -> None:
    if not att or att["status"] != "active":
        await send_menu(bot, user_id)
        return
    await clear_menu(bot, user_id)
    att_id = att["id"]
    st = engine_state(att)
    if not go:
        cancel_timer(att_id)
        db.drop_attempt(att_id)
        await delete_msg(bot, user_id, st.get("msg_id"))
        activity_log.event(f"🗑 {user_id}: сбросил тест #{att_id}")
        await send_menu(bot, user_id)
        return
    await guarded(bot, user_id, att_id, reshow(bot, user_id, att))


PAUSE_TEXT = "⏸ Пауза. Продолжим с нового задания."
LOST_TEXT = "⚠️ Связь с Telegram прервалась.\nПродолжим с нового задания."


async def reshow(bot, user_id: int, att, lost: bool = False) -> None:
    """Show the current step again as a new message: after «Продолжить», or after a Telegram failure (`lost`:
    an item that may not have reached the screen is not counted, a new one comes instead)."""
    att_id = att["id"]
    st = engine_state(att)
    phase = st.get("phase")
    if phase == "rules":
        st["ui"] += 1
        await show(bot, user_id, att_id, st, text=RULES.format(minutes=MODE_MIN[att["mode"]]), new=True,
                   markup=kb([[("▶️ Начать", f"r:{att_id}:{st['ui']}")]]))
    elif phase in ("intro", "practice_fb"):
        await begin_block(bot, user_id, att_id, st, new=True)
    elif phase == "item" and not lost:
        await resend_item(bot, user_id, att_id, st)
    elif phase == "between":
        await show_between(bot, user_id, att_id, st, new=True)
    else:  # an item after a failure; answered, timeout, paused, span phases
        await pause(bot, user_id, att_id, st, LOST_TEXT if lost else PAUSE_TEXT, new=True)


async def guarded(bot, user_id: int, att_id: int, step) -> None:
    """Run a test step. If Telegram stays unreachable even after the retries (TgRequest), show the test again
    from the state saved in the DB: no answer is lost or counted twice, the user isn't left with dead buttons."""
    try:
        await step
    except NetworkError as e:
        if isinstance(e, BadRequest):
            raise
        log.warning("attempt %s: Telegram failed mid-step: %s", att_id, e)
        activity_log.event(f"⚠️ {user_id}: сбой связи с Telegram, тест #{att_id} показан заново")
        await interrupted(bot, user_id, att_id)


async def interrupted(bot, user_id: int, att_id: int) -> None:
    cancel_timer(att_id)
    att = db.get_attempt(att_id, user_id)
    if att and att["status"] == "done":          # the test is over, only the result card got lost
        await send_result(bot, user_id, att_id, json.loads(att["result"]), att["mode"], att["attempt_no"],
                          att["finished_at"])
    elif att and att["status"] == "active":
        await reshow(bot, user_id, att, lost=True)


# ---------- handlers: text ----------

async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    global running
    if reject(update):
        return
    at = time.time()
    msg = update.message
    user_id = update.effective_user.id
    bot = context.bot
    text = msg.text or ""
    running += 1
    try:
        async with lock_for(user_id):
            db.touch_user(user_id, update.effective_user.username, update.effective_user.first_name)
            if user_id in pending_age:
                digits_only = "".join(ch for ch in text if ch.isdigit())
                age = int(digits_only) if digits_only and len(digits_only) <= 3 else None
                await delete_msg(bot, user_id, msg.message_id)
                if age is None or not norms.MIN_AGE <= age <= norms.MAX_AGE:
                    await flash(bot, user_id, f"Нужен возраст числом, от {norms.MIN_AGE} до {norms.MAX_AGE}.")
                    return
                mode = pending_age.pop(user_id)
                db.set_age(user_id, age)
                await start_attempt(bot, user_id, mode, age)
                return
            att = db.active_attempt(user_id)
            if not att:
                await delete_msg(bot, user_id, msg.message_id)
                await send_menu(bot, user_id)
                return
            await guarded(bot, user_id, att["id"], typed_answer(bot, user_id, att, msg.message_id, text, at))
    finally:
        running -= 1


async def typed_answer(bot, user_id: int, att, msg_id: int, text: str, at: float) -> None:
    """A message during the test: the next number of a series or the digits in reverse."""
    st = engine_state(att)
    att_id = att["id"]
    phase, item = st.get("phase"), st.get("item") or {}
    dom = item.get("domain")
    if dom == "series" and phase in ("intro", "item"):
        ok, value = series.check(item, text)
        if value is None:
            await flash(bot, user_id, "Нужно число — например, 42", also_delete=msg_id)
            return
        await delete_msg(bot, user_id, msg_id)
        if st.get("practice"):
            await practice_feedback(bot, user_id, att_id, st, ok, None)
            return
        if at > st["deadline"] + GRACE:
            cancel_timer(att_id)
            await on_timeout(bot, user_id, att_id, st)
            return
        await answer_item(bot, user_id, att_id, st, ok, str(value), at=at)
        await after_answer(bot, user_id, att_id, st)
    elif dom == "digits" and phase == "span_input":
        if not any(ch.isdigit() for ch in text):
            await flash(bot, user_id, "Нужны цифры — например, 173", also_delete=msg_id)
            return
        await delete_msg(bot, user_id, msg_id)
        if not st.get("practice") and at > st["deadline"] + GRACE:
            cancel_timer(att_id)
            await on_timeout(bot, user_id, att_id, st)
            return
        await span_answer(bot, user_id, att_id, st, text, at)
    else:
        await delete_msg(bot, user_id, msg_id)
        if phase == "span_show":
            return
        await flash(bot, user_id, "Ответ — кнопками под заданием 👆")


# ---------- errors ----------

last_error_notice = 0.0


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    global last_error_notice
    err = context.error
    if update is None and isinstance(err, NetworkError) and not isinstance(err, BadRequest):
        log.warning("Telegram unreachable for a moment: %s", err)   # getUpdates: PTB repeats it by itself
        return
    log.error("Unhandled error", exc_info=err)
    if isinstance(err, Forbidden):
        return
    activity_log.event(f"⚠️ ошибка: {type(context.error).__name__}: {str(context.error)[:200]}")
    if isinstance(update, Update) and is_allowed(update):
        try:
            await context.bot.send_message(update.effective_user.id, "⚠️ Что-то пошло не так. /start — продолжить тест.")
        except TelegramError:
            pass
    if ADMIN_ID and time.monotonic() - last_error_notice >= 60:
        last_error_notice = time.monotonic()
        try:
            await context.bot.send_message(ADMIN_ID, f"⚠️ IQ-бот: {type(context.error).__name__}: "
                                                     f"{str(context.error)[:500]}")
        except TelegramError:
            pass


# ---------- self-restart on code change ----------

def code_files() -> list[Path]:
    return sorted(BOT_DIR.glob("*.py")) + sorted((BOT_DIR / "items").glob("*.py"))


def code_fingerprint() -> str:
    h = hashlib.sha256()
    for path in code_files() + [BOT_DIR / ".env"]:
        if path.exists():
            h.update(path.name.encode())
            h.update(path.read_bytes())
    return h.hexdigest()


STARTUP_FINGERPRINT = code_fingerprint()
change_seen_at: float | None = None
RESTART_WAIT = 15 * 60   # wait up to 15 min for people to finish the item on screen


def busy_attempts() -> int:
    return sum(1 for a in db.all_active() if engine_state(a).get("phase") in ("item", "span_show", "span_input"))


async def maybe_restart(app: Application) -> None:
    global STARTUP_FINGERPRINT, change_seen_at
    if code_fingerprint() == STARTUP_FINGERPRINT:
        change_seen_at = None
        return
    try:
        for path in code_files():
            py_compile.compile(str(path), doraise=True)
    except py_compile.PyCompileError as e:
        log.error("New code does not compile, not restarting: %s", e)
        if ADMIN_ID:
            await app.bot.send_message(ADMIN_ID, f"⚠️ Код IQ-бота изменён, но не компилируется:\n{e.msg[:3000]}")
        STARTUP_FINGERPRINT = code_fingerprint()
        return
    change_seen_at = change_seen_at or time.time()
    if running or span_tasks or (busy_attempts() and time.time() - change_seen_at < RESTART_WAIT):
        return
    log.info("Code changed, restarting")
    os.kill(os.getpid(), 15)


async def periodic(context: ContextTypes.DEFAULT_TYPE) -> None:
    n = db.expire_old(ATTEMPT_TTL)
    if n:
        log.info("Expired %d attempts", n)
    await maybe_restart(context.application)


async def on_startup(app: Application) -> None:
    activity_log.cleanup()
    await app.bot.set_my_commands([BotCommand("start", "Начать или продолжить тест"),
                                   BotCommand("results", "Мои результаты"),
                                   BotCommand("about", "Как устроен тест")])
    try:
        await app.bot.set_my_short_description("Адаптивный тест интеллекта: логика, числа, слова, пространство, "
                                               "память. IQ относительно ровесников.")
        await app.bot.set_my_description(
            "🧠 Тест интеллекта на русском.\n\n5 блоков: матрицы, числовые ряды, слова, сгибание листа, цифры "
            "наоборот. Задания подбираются под ваш уровень (IRT), результат — IQ с поправкой на возраст, "
            "90%-й интервал точности и профиль способностей.\n\nПолный тест — около 30 минут, короткий — 15.")
    except TelegramError as e:
        log.warning("description: %s", e)
    # tests that were on screen during the restart
    for att in db.all_active():
        st = engine_state(att)
        user_id, att_id = att["user_id"], att["id"]
        phase = st.get("phase")
        try:
            if phase == "item" and st.get("deadline", 0) - time.time() > 5:
                arm_timer(app.bot, user_id, att_id, st)
            elif phase == "span_input" and not st.get("practice") and st.get("deadline", 0) - time.time() > 5:
                arm_timer(app.bot, user_id, att_id, st)
            elif phase in ("item", "span_show", "span_input"):
                await pause(app.bot, user_id, att_id, st, "⏸ Бот обновлялся — это задание не считается.\n"
                                                          "Продолжим с нового.")
            elif phase == "answered":       # stopped between an answer and the next item
                await pause(app.bot, user_id, att_id, st, PAUSE_TEXT)
        except TelegramError as e:
            log.warning("restore %s: %s", att_id, e)
    log.info("Started; active attempts: %d", len(db.all_active()))


def main() -> None:
    os.umask(0o077)          # the DB (with its -wal/-shm files) and logs are readable by the owner only
    if not TOKEN:
        sys.exit(f"Set TELEGRAM_BOT_TOKEN in {BOT_DIR / '.env'}")
    db.conn()
    request = TgRequest(connection_pool_size=256)      # the pool size PTB itself gives the bot
    app = (Application.builder().token(TOKEN).request(request).concurrent_updates(True)
           .post_init(on_startup).build())
    app.add_handler(CommandHandler("start", cmd_start, filters=filters.UpdateType.MESSAGE))
    app.add_handler(CommandHandler("results", cmd_results, filters=filters.UpdateType.MESSAGE))
    app.add_handler(CommandHandler("about", cmd_about, filters=filters.UpdateType.MESSAGE))
    app.add_handler(CommandHandler("stats", cmd_stats, filters=filters.UpdateType.MESSAGE))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.UpdateType.MESSAGE & filters.TEXT & ~filters.COMMAND, on_text))
    app.add_error_handler(on_error)
    app.job_queue.run_repeating(periodic, interval=30, first=30)
    log.info("Bot starting (%s)", "public" if PUBLIC else f"allowed: {sorted(ALLOWED_IDS)}")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
