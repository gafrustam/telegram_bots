#!/usr/bin/env python3
"""Spaced-repetition flashcards in Telegram (an Anki you don't have to open).

FSRS-6 scheduling (srs.py), PostgreSQL storage (db.py). The whole UI lives in one "screen" message
per user that is edited in place; the user's own inputs are deleted to keep the chat clean.
Reminders are rare: only when reviews are really due, at the user's usual study time, with back-off.
Study sessions are kept in the DB: one left in the middle is paused (its card turns into a summary of what
was done) and goes on the same day.
"""

import asyncio
import csv
import hashlib
import html
import io
import json
import logging
import os
import py_compile
import sys
import time
from collections import Counter, deque
from datetime import datetime, time as dtime, timedelta
from pathlib import Path

from telegram import BotCommand, BotCommandScopeChat, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest, Forbidden, NetworkError, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import activity_log as alog
import db
import srs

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
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0"))  # gets error reports
# empty = public bot (anyone can use it); numeric IDs separated by commas = private bot
ALLOWED = {int(x) for x in os.environ.get("ALLOWED_USER_IDS", "").replace(" ", "").split(",") if x}
PUBLIC = not ALLOWED
DATABASE_URL = os.environ.get("DATABASE_URL", "")
CATALOG_DIR = BOT_DIR / "catalog"
RATE_LIMIT = (25, 10.0)  # at most 25 updates per 10 seconds per user
MAX_DECKS = 100
MAX_NOTES = 20000

NOTIFY_HOURS = (9, 22)          # reminders only between 09:00 and 22:00 local time
NOTIFY_GAP = timedelta(hours=20)  # at most one reminder a day; grows if reminders are ignored
NOTIFY_MIN_CARDS = 5            # a handful of due cards can wait a day — fewer pings
DEFAULT_STUDY_HOUR = 19
PAGE = 8
DAYS_ON_STATS = 7   # latest study days on the statistics screen
DAYS_PAGE = 30      # and on a page of the full list
MAX_FILE = 1024 * 1024
WEEKDAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
DECK_EMOJI = "📘📗📙📕📓📔"

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("apscheduler").setLevel(logging.WARNING)
log = logging.getLogger("bot")

modes: dict[int, dict] = {}     # uid -> what the next text message means (add cards, rename, ...)
quick_stash: dict[int, dict] = {}  # uid -> cards sent without choosing a deck, waiting for a deck button
locks: dict[int, asyncio.Lock] = {}
busy = 0
last_activity = 0.0


def lock(uid: int) -> asyncio.Lock:
    return locks.setdefault(uid, asyncio.Lock())


def esc(s) -> str:
    return html.escape(str(s), quote=False)


def short(s: str, n: int) -> str:
    s = " ".join(s.split())
    return s if len(s) <= n else s[: n - 1] + "…"


def kb(*rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(t, callback_data=d) for t, d in row] for row in rows if row])


def plural(n: int, one: str, few: str, many: str) -> str:
    n10, n100 = n % 10, n % 100
    word = one if n10 == 1 and n100 != 11 else few if 2 <= n10 <= 4 and not 12 <= n100 <= 14 else many
    return f"{n} {word}"


def answers_word(n: int) -> str:
    return plural(n, "ответ", "ответа", "ответов")


def cards_word(n: int) -> str:
    return plural(n, "карточка", "карточки", "карточек")


def permitted(uid: int) -> bool:
    return PUBLIC or uid in ALLOWED


def is_allowed(update: Update) -> bool:
    """Private chats only; in a private bot — only the listed users."""
    user, chat = update.effective_user, update.effective_chat
    return bool(user and chat and chat.type == "private" and chat.id == user.id and permitted(user.id))


recent: dict[int, deque] = {}


def rate_limited(uid: int) -> bool:
    limit, window = RATE_LIMIT
    q = recent.setdefault(uid, deque())
    now = time.monotonic()
    while q and now - q[0] > window:
        q.popleft()
    q.append(now)
    return len(q) > limit


def reject(update: Update) -> bool:
    if not is_allowed(update):
        log.warning("Rejected update from %s", update.effective_user and update.effective_user.id)
        return True
    if rate_limited(update.effective_user.id):
        log.warning("Rate limited %s", update.effective_user.id)
        return True
    return False


# ---------- the screen message ----------

KEEP = "!"  # callback data prefix: the message with this button is kept, the next screen is sent anew


async def show(bot, uid: int, text: str, markup=None, *, query=None, new: bool = False) -> int:
    """Show a screen: edit the current screen message (or the one whose button was pressed);
    with new=True send a fresh message at the bottom of the chat and delete the old one.
    Returns the id of the message showing the screen."""
    user = await db.ensure_user(uid)
    screen = user["screen_msg_id"]
    if query and query.data.startswith(KEEP):
        query = None  # the pressed message stays in the chat as it is
    target = query.message.message_id if query else screen
    quiet = False
    if not new and target and (user["voice_msg_id"] or 0) > target:
        new = quiet = True  # voice messages stay in the chat: the screen goes below them, silently like an edit
    if not new and target:
        try:
            await bot.edit_message_text(text, uid, target, reply_markup=markup, parse_mode=ParseMode.HTML,
                                        disable_web_page_preview=True)
            if target != screen:
                await delete(bot, uid, screen)
                await db.set_user(uid, screen_msg_id=target)
            return target
        except BadRequest as e:
            if "not modified" in str(e):
                return target
            log.info("Edit failed (%s), sending a new screen", e)
    msg = await bot.send_message(uid, text, reply_markup=markup, parse_mode=ParseMode.HTML,
                                 disable_web_page_preview=True, disable_notification=quiet)
    await delete(bot, uid, screen if screen != msg.message_id else None)
    if query and query.message.message_id not in (screen, msg.message_id):
        await delete(bot, uid, query.message.message_id)
    await db.set_user(uid, screen_msg_id=msg.message_id)
    return msg.message_id


async def delete(bot, chat_id: int, msg_id) -> None:
    if msg_id:
        try:
            await bot.delete_message(chat_id, msg_id)
        except BadRequest:
            # a bot can't delete messages older than 48 hours: at least take the stale buttons away
            try:
                await bot.edit_message_reply_markup(chat_id, msg_id, reply_markup=None)
            except TelegramError:
                pass
        except TelegramError:
            pass


# ---------- home, decks ----------

def estimate_minutes(reviews: int, new: int) -> int:
    return max(1, round((reviews * 8 + new * 25) / 60))


def deck_title(d) -> str:
    return f"{d['emoji']} {d['name']}"


async def home_screen(uid: int, header: str = ""):
    now = srs.now_utc()
    decks = await db.decks_overview(uid, now)
    lines = [header] if header else []
    if not decks:
        lines += [
            "🧠 <b>Карточки с интервальным повторением</b>",
            "",
            "Запоминай слова — и что угодно — надолго. Я слежу за кривой забывания каждой карточки "
            "(алгоритм FSRS, как в современной Anki) и показываю её ровно тогда, когда ты вот-вот "
            "начнёшь её забывать. Так на запоминание уходит меньше всего повторений.",
            "",
            "Возьми готовую колоду или создай свою — например, «🇬🇧 English».",
        ]
        return "\n".join(lines), kb([("📦 Готовые колоды", "cat")], [("➕ Создать свою колоду", "dn")],
                                    [("⚙️ Настройки", "set")])

    cur, _ = await db.streak(uid, now)
    today = await db.today_stats(uid, now)
    streak_text = f"🔥 Серия: {plural(cur, 'день', 'дня', 'дней')}" if cur else "🔥 Серия начнётся с первого повторения"
    lines += ["🧠 <b>Карточки</b>", f"{streak_text} · сегодня {answers_word(today['n'])}", ""]
    cap = await db.new_left_today(uid, now)
    user = await db.get_user(uid)
    due_total = sum(d["due_review"] + d["due_learning"] for d in decks)
    new_total = min(sum(db.new_available(d) for d in decks), cap)
    deck_rows = []
    for d in decks:
        due = d["due_review"] + d["due_learning"]
        # reviews only: new cards come from all decks together, how many of them — is in the plan above
        deck_rows.append([(deck_title(d) + (f" · 🔁{due}" if due else ""), f"d:{d['id']}")])
    if due_total + new_total:
        lines.append(f"📅 <b>План на сегодня:</b> 🔁 {due_total} повторить · 🆕 {new_total} новых "
                     f"(≈{estimate_minutes(due_total, new_total)} мин)")
        if await db.is_beginner(uid):  # hints for the first answers only, after that they're noise
            if new_total and len(decks) > 1:
                lines.append(f"Новые берутся из всех колод понемногу — не больше {user['new_per_day']} в день, "
                             "чтобы повторения не копились (лимит — в ⚙️ Настройках).")
            lines += ["", "▶️ «Учить всё» — карточки из всех колод вперемешку. Хочешь одну колоду — выбери её ниже."]
    else:
        fc = await db.forecast(uid, now, 3)
        nxt = next(((day, n) for day, n in fc[1:] if n), None)
        lines.append("🎉 На сегодня всё повторено!" + (
            f"\n📅 Дальше: {WEEKDAYS[nxt[0].weekday()]} {nxt[0]:%d.%m} — {cards_word(nxt[1])}" if nxt else ""))
    rows = []
    if due_total + new_total:
        rows.append([(f"▶️ Учить всё · {due_total + new_total}", "st:0")])
    if any(d["new_ready"] for d in decks):
        rows.append([(MORE_NEW_BUTTON, "more:0")])
    rows += deck_rows
    rows += [[("➕ Добавить карточки", "add"), ("📦 Готовые колоды", "cat")],
             [("📊 Статистика", "stats"), ("🔍 Поиск", "srch"), ("⚙️", "set")]]
    return "\n".join(lines), kb(*rows)


async def decks_screen(uid: int):
    decks = await db.decks_overview(uid, srs.now_utc())
    lines = ["📚 <b>Колоды</b>", ""]
    rows = []
    for d in decks:
        due = d["due_review"] + d["due_learning"]
        lines.append(f"{esc(deck_title(d))} — {cards_word(d['total'])}")
        rows.append([(deck_title(d) + (f" · 🔁{due}" if due else ""), f"d:{d['id']}")])
    if not decks:
        lines.append("Пока нет ни одной колоды.")
    rows += [[("➕ Новая колода", "dn"), ("📦 Готовые", "cat")], [("⬅️ Назад", "h")]]
    return "\n".join(lines), kb(*rows)


def forecast_lines(fc) -> list[str]:
    peak = max((n for _, n in fc), default=0)
    out = []
    for i, (day, n) in enumerate(fc):
        name = "Сегодня" if i == 0 else "Завтра" if i == 1 else f"{WEEKDAYS[day.weekday()]} {day:%d.%m}"
        blocks = "▇" * max(1, round(8 * n / peak)) if n and peak else "·"
        out.append(f"{name}: {blocks} {n}")
    return out


def avg_memory(rows, now) -> float | None:
    rs = [srs.retrievability(r["stability"], r["last_review"], now) for r in rows]
    rs = [r for r in rs if r is not None]
    return sum(rs) / len(rs) if rs else None


async def deck_screen(uid: int, deck_id: int, header: str = ""):
    now = srs.now_utc()
    d = next((x for x in await db.decks_overview(uid, now) if x["id"] == deck_id), None)
    if not d:
        return await decks_screen(uid)
    young = d["review"] - d["mature"]
    lines = [header] if header else []
    lines += [f"{esc(d['emoji'])} <b>{esc(d['name'])}</b>", ""]
    lines.append(f"🗂 Всего: {d['total']} · 🆕 {d['new']} · 🌱 {d['learning']} · 🌿 {young} · 🌳 {d['mature']}")
    extra = []
    if d["leeches"]:
        extra.append(f"🩸 трудных: {d['leeches']}")
    if d["suspended"]:
        extra.append(f"⏸ на паузе: {d['suspended']}")
    if extra:
        lines.append(" · ".join(extra))
    due = d["due_review"] + d["due_learning"]
    new = min(db.new_available(d), await db.new_left_today(uid, now))
    lines.append(f"📅 Сегодня: 🔁 {due} повторить · 🆕 {new} новых")
    mem = avg_memory(await db.memory_cards(uid, deck_id), now)
    if mem is not None:
        lines.append(f"🧠 Память сейчас: {srs.fmt_pct(mem)} · цель {srs.fmt_pct(d['retention'])}")
    tr = await db.true_retention(uid, now, 30, deck_id)
    if tr["n"] >= 10:
        lines.append(f"🎯 Реально вспоминаешь: {round(100 * tr['ok'] / tr['n'])}% "
                     f"(за 30 дней, {plural(tr['n'], 'ответ', 'ответа', 'ответов')})")
    if d["review"]:
        lines += ["", "📈 <b>Прогноз повторений</b>"] + forecast_lines(await db.forecast(uid, now, 7, deck_id))
    rows = []
    if due + new:
        rows.append([(f"▶️ Учить эту колоду · {due + new}", f"st:{deck_id}")])
    if d["new_ready"]:
        rows.append([(MORE_NEW_BUTTON, f"more:{deck_id}")])
    rows += [[("➕ Добавить", f"a:{deck_id}"), ("🗂 Карточки", f"cl:{deck_id}:0")],
             [("⚙️ Настройки колоды", f"ds:{deck_id}")], [("🏠 Меню", "h")]]
    return "\n".join(lines), kb(*rows)


async def deck_settings_screen(uid: int, deck_id: int, header: str = ""):
    d = await db.get_deck(uid, deck_id)
    if not d:
        return await decks_screen(uid)
    ret = round(d["retention"], 2)
    rev = "да" if d["reverse"] else "нет"
    lines = [header] if header else []
    lines += [
        f"⚙️ <b>Настройки · {esc(deck_title(d))}</b>", "",
        f"🆕 Новых в день: <b>{d['new_per_day']}</b>",
        f"🎯 Целевая память: <b>{round(ret * 100)}%</b>",
        f"🗣 Закрепилось слово — вспоминать его по переводу: <b>{rev}</b>",
        f"✍️ Ответ вводом: <b>{'вкл' if d['typing'] else 'выкл'}</b>",
        f"🔊 Озвучка: <b>{LANG_FLAG.get(d['lang'] or '', 'выкл')}</b>",
    ]
    mark = lambda ok, label: ("✅ " if ok else "") + label  # noqa: E731
    rows = [
        [(mark(d["new_per_day"] == n, str(n)), f"dset:{deck_id}:new:{n}") for n in (5, 10, 20, 30, 50)],
        [(mark(ret == r, f"{round(r * 100)}%"), f"dset:{deck_id}:ret:{r}") for r in (0.85, 0.9, 0.95)],
        [(f"🗣 По переводу: {rev}", f"dset:{deck_id}:rev:{0 if d['reverse'] else 1}"),
         (f"✍️ Ввод: {'вкл' if d['typing'] else 'выкл'}", f"dset:{deck_id}:typ:{0 if d['typing'] else 1}")],
        [(("✅" if d["lang"] == code else "") + flag, f"dset:{deck_id}:lng:{code}") for code, flag in LANGS]
        + [(("✅" if not d["lang"] else "") + "🔇", f"dset:{deck_id}:lng:-")],
        [("✏️ Переименовать", f"drn:{deck_id}"), ("🗑 Удалить колоду", f"ddel:{deck_id}")],
        [("⬅️ К колоде", f"d:{deck_id}")],
    ]
    return "\n".join(lines), kb(*rows)


# ---------- cards ----------

def card_button(c, now) -> str:
    emoji, _ = srs.status(c)
    leech = "🩸" if c["lapses"] >= srs.LEECH_LAPSES else ""
    r = srs.retrievability(c["stability"], c["last_review"], now, params=c["params"])
    tail = f" · {srs.fmt_pct(r)}" if r is not None and not c["suspended"] else ""
    return f"{emoji}{leech} {short(c['note_front'], 20)} → {short(c['note_back'], 16)}{tail}"


async def cards_screen(uid: int, deck_id: int, page: int):
    d = await db.get_deck(uid, deck_id)
    if not d:
        return await decks_screen(uid)
    rows_db, total = await db.list_cards(uid, deck_id, page * PAGE, PAGE)
    pages = max(1, -(-total // PAGE))
    if page >= pages and page > 0:
        return await cards_screen(uid, deck_id, pages - 1)
    now = srs.now_utc()
    lines = [f"🗂 <b>{esc(deck_title(d))}</b> · {cards_word(total)}"]
    if not total:
        lines += ["", "Пусто. Добавь первые карточки!"]
    rows = [[(card_button(c, now), f"c:{c['id']}:{page}")] for c in rows_db]
    if pages > 1:
        rows.append([("◀️", f"cl:{deck_id}:{(page - 1) % pages}"), (f"{page + 1}/{pages}", "noop"),
                     ("▶️", f"cl:{deck_id}:{(page + 1) % pages}")])
    rows += [[("➕ Добавить", f"a:{deck_id}"), ("⬅️ К колоде", f"d:{deck_id}")]]
    return "\n".join(lines), kb(*rows)


def examples_html(extra: str) -> str:
    """A card's examples, one per line, with the form each one shows in bold."""
    lines = filter(None, map(str.strip, extra.splitlines()))
    return "\n".join("💬 <i>" + srs.EXAMPLE_MARK.sub(r"<b>\1</b>", esc(line)) + "</i>" for line in lines)


async def card_screen(uid: int, card_id: int, page: int, header: str = ""):
    c = await db.get_card(uid, card_id)
    if not c:
        return await home_screen(uid, "⚠️ Карточка не найдена")
    now = srs.now_utc()
    emoji, name = srs.status(c)
    lines = [header] if header else []
    lines += [f"{emoji} {name} · {esc(c['deck_emoji'])} {esc(c['deck_name'])}",
              "", f"<b>{esc(c['front'])}</b>", "━━━━━━━━━━━━", esc(c["back"]), ""]
    if c["extra"]:
        lines += [examples_html(c["extra"]), ""]
    if c["lapses"] >= srs.LEECH_LAPSES:
        lines += [f"🩸 Трудная: забыта {c['lapses']} раз. Помогает переформулировать — короче, с примером "
                  "или ассоциацией.", ""]
    if c["reps"] == 0:
        lines.append("Ещё не изучалась — появится среди новых.")
    else:
        r = srs.retrievability(c["stability"], c["last_review"], now, params=c["params"])
        lines.append(f"🧠 Шанс вспомнить сейчас: <b>{srs.fmt_pct(r)}</b>")
        if not c["suspended"]:
            how = " · 🗣 по переводу" if srs.production(c) else ""
            lines.append(f"📅 Следующее повторение: {srs.fmt_when(c['due'], now)} ({srs.fmt_dt(c['due'])}){how}")
        if c["stability"]:
            lines.append(f"💪 Стабильность памяти: {srs.fmt_days(c['stability'])}")
        if c["difficulty"]:
            lines.append(f"🎚 Сложность: {srs._num(c['difficulty'])} из 10")
        lines.append(f"🔁 Повторений: {c['reps']} · забываний: {c['lapses']}")
        hist = await db.card_history(card_id)
        if hist:
            lines.append("📜 История: " + "".join(srs.RATING_DOT[h["rating"]] for h in hist))
        if c["stability"] and c["last_review"]:
            week = srs.retrievability(c["stability"], c["last_review"], now + timedelta(days=7), params=c["params"])
            month = srs.retrievability(c["stability"], c["last_review"], now + timedelta(days=30), params=c["params"])
            lines.append(f"📉 Без повторений: через неделю {srs.fmt_pct(week)}, через месяц {srs.fmt_pct(month)}")
    back = f"cl:{c['deck_id']}:{page}" if page >= 0 else "srch"
    voice = [("🔊", f"tts:{card_id}")] if c["lang"] in VOICES else []
    rows = [
        [("✏️ Вопрос", f"ce:{card_id}:q:{page}"), ("✏️ Ответ", f"ce:{card_id}:a:{page}"),
         ("✏️ Пример", f"ce:{card_id}:x:{page}")],
        [("▶️ Вернуть" if c["suspended"] else "⏸ Пауза", f"cs:{card_id}:{page}"),
         ("♻️ Учить заново", f"cr:{card_id}:{page}")],
        voice + [("🗑 Удалить", f"cdel:{card_id}:{page}"), ("⬅️ Назад", back)],
    ]
    return "\n".join(lines), kb(*rows)


async def add_screen(uid: int, deck_id: int):
    d = await db.get_deck(uid, deck_id)
    mode = modes.get(uid, {})
    lines = [f"➕ <b>Добавление в {esc(deck_title(d))}</b>", ""]
    if mode.get("front"):
        lines += [f"Вопрос: <b>{esc(mode['front'])}</b>", "", "✏️ Теперь пришли ответ (можно в несколько строк)."]
        return "\n".join(lines), kb([("✖️ Отмена", f"a:{deck_id}")])
    lines += [
        "Пришли карточки — по одной на строку:",
        "<code>apple — яблоко</code>",
        "<code>to give up | сдаваться, бросать</code>",
        "Разделитель — тире, «|», «;» или Tab. Можно сразу длинный список или файл .txt/.csv.",
        "Только вопрос без ответа — спрошу ответ отдельным сообщением.",
    ]
    if mode.get("result"):
        lines += ["", mode["result"]]
    if mode.get("count"):
        lines.append(f"\n📥 Добавлено за этот раз: {mode['count']}")
    return "\n".join(lines), kb([("✅ Готово", f"d:{deck_id}")])


def add_result(added, dups, bad) -> str:
    parts = []
    if added:
        listed = "\n".join(f"  • {esc(short(f, 30))} — {esc(short(b, 30))}" for f, b in added[:10])
        more = f"\n  …и ещё {len(added) - 10}" if len(added) > 10 else ""
        parts.append(f"✅ Добавлено {len(added)}:\n{listed}{more}")
    if dups:
        parts.append("⚠️ Уже есть в колоде: " + esc(", ".join(short(x, 20) for x in dups[:10])))
    if bad:
        parts.append("❓ Не понял строки (нет разделителя): " + esc(", ".join(short(x, 20) for x in bad[:5])))
    return "\n".join(parts)


async def add_pairs(uid: int, deck_id: int, pairs, bad=()) -> tuple[str, int]:
    d = await db.get_deck(uid, deck_id)
    room = MAX_NOTES - await db.count_notes(uid)
    if room <= 0:
        return f"⚠️ Достигнут предел: {MAX_NOTES} карточек на пользователя", 0
    added, dups = await db.add_notes(d, list(pairs)[:room])
    if added:
        alog.event(f"➕ [{uid}] {len(added)} карт. в «{d['name']}»: " + "; ".join(f"{f} — {b}" for f, b in added[:20]))
    return add_result(added, dups, list(bad)), len(added)


# ---------- study ----------

MORE_NEW = 20  # new cards added by the "more" button on top of today's limits
MORE_NEW_BUTTON = f"🆕 Учить новые · +{MORE_NEW}"
IDLE_PAUSE = timedelta(minutes=10)  # a session untouched this long is paused: its card becomes a summary
NUDGE_AFTER = timedelta(minutes=2)  # learning steps that wait are nudged once the user has been away this long
NUDGE_WINDOW = timedelta(hours=1)  # ...and after a finished session only within this time
STALE_SESSION = timedelta(hours=6)  # an unfinished session untouched this long ends where it stopped


async def start_session(bot, uid: int, scope: int, reviews_only: bool = False, new_first: bool = False):
    """Go on with today's unfinished session of this scope (its pause summary goes away: the session will
    end with one summary for all of it), or start a new one."""
    s, old_summary = await db.start_session(uid, scope, reviews_only, new_first, srs.now_utc())
    await delete(bot, uid, old_summary)
    return s


def continue_data(s) -> str:
    return f"st:{s['scope']}" + (":r" if s["reviews_only"] else ":n" if s["new_first_at"] else "")


def study_header(c, s, done: int, left: int) -> str:
    where = f"{esc(c['deck_emoji'])} {esc(c['deck_name'])}" if s["scope"] else "📚 Все колоды"
    total = done + max(left, 1)
    return f"{where} · {done + 1}/{total} {srs.bar(done, total)}"


def card_status_line(c, now, prod: bool) -> str:
    if c["reps"] == 0:
        line = "🆕 Новая карточка"
    elif c["state"] == 1:
        line = "🌱 Изучение"
    elif c["state"] == 3:
        line = "🔄 Переучивание — недавно забылась"
    else:
        r = srs.retrievability(c["stability"], c["last_review"], now, prod, c["params"])
        line = ("🗣 Вспомни слово" if prod else "🔁 Повторение") + f" · шанс вспомнить {srs.fmt_pct(r)}"
    if c["lapses"] >= srs.LEECH_LAPSES:
        line += " · 🩸"
    return line


async def study_screen(uid: int, s, c, reveal: bool, typed: str | None = None):
    now = srs.now_utc()
    prod = srs.production(c)
    # the harder review of a word that holds well: its translation is the question, the word is the answer
    question, answer = (c["back"], c["front"]) if prod else (c["front"], c["back"])
    scope = s["scope"]
    done = (await db.session_stats(s["id"]))["n"]
    counts = await db.queue_counts(uid, scope, now, s["reviews_only"])
    left = counts["review"] + counts["learning"] + counts["new"]
    lines = [study_header(c, s, done, left), card_status_line(c, now, prod), "", f"<b>{esc(question)}</b>"]
    tail = []
    if c["lang"] in VOICES and not (prod and c["typing"] and not reveal):  # there the voice would say the answer
        tail.append(("🔊", f"tts:{c['id']}"))
    if s["undo"]:
        tail.append(("↩️ Отменить", f"u:{scope}"))
    tail.append(("⏹ Закончить", f"end:{scope}"))
    if prod and not reveal and await db.prod_reviews(uid) < 3:
        lines += ["", "<i>Слово закрепилось — теперь вспомни его сам, по переводу.</i>"]
    if not reveal and c["typing"]:
        lines += ["", "✍️ Напиши ответ сообщением — или подсмотри."]
        return "\n".join(lines), kb([("👁 Показать ответ", f"sh:{scope}:{c['id']}")], tail)

    # without typing mode the answer is hidden under a spoiler: tap it to check yourself, then rate
    hide = (lambda t: f"<tg-spoiler>{t}</tg-spoiler>") if not reveal else (lambda t: t)
    lines += ["━━━━━━━━━━━━", hide(esc(answer))]
    if c["extra"]:
        lines += ["", hide(examples_html(c["extra"]))]
    suggested = None
    if typed is not None:
        verdict, _ = srs.check_answer(typed, answer)
        lines.append("")
        if verdict == "exact":
            lines.append("✅ Верно!")
            suggested = 3
        elif verdict == "close":
            lines.append(f"🟡 Почти: «{esc(short(typed, 100))}»")
            suggested = 2
        else:
            lines.append(f"❌ Ты ответил: «{esc(short(typed, 100))}»")
            suggested = 1
    beginner = await db.is_beginner(uid)
    if not reveal and beginner:
        lines += ["", "🤔 Вспомни ответ → нажми на скрытый текст, чтобы проверить себя → оцени, как вспомнилось. "
                      "Можно и написать ответ сообщением — я проверю."]
    if beginner:
        lines += ["", "<i>Время на кнопке — когда карточка вернётся. Чем легче вспомнил, тем позже.</i>"]
    outs = srs.preview(c, c["retention"], now)
    btn = []
    for rating in (1, 2, 3, 4):
        label = f"{srs.RATING_LABEL[rating]} · {srs.fmt_interval(outs[rating].interval)}"
        btn.append(("👉 " + label if rating == suggested else label, f"r:{scope}:{c['id']}:{rating}"))
    return "\n".join(lines), kb(btn[:2], btn[2:], tail)


async def show_next(bot, uid: int, s, query=None, exclude: int = 0) -> None:
    now = srs.now_utc()
    s = await db.get_session(s["id"])  # fresh: undo and counters may have just changed
    c = await db.next_card(uid, s["scope"], now, exclude, s["reviews_only"], s["new_first_at"])
    if not c:
        await finish_session(bot, uid, s, query, finished=True)
        return
    text, markup = await study_screen(uid, s, c, reveal=False)
    # Telegram keeps a tapped spoiler open in an edited message, so a card hidden under a spoiler
    # needs a fresh message — otherwise the next answer shows up already revealed
    msg_id = await show(bot, uid, text, markup, query=query, new=not c["typing"])
    await db.update_session(s["id"], card_id=c["id"], card_msg_id=msg_id, shown_at=now, last_at=now, paused=False)


async def more_new_possible(uid: int, scope: int, now) -> bool:
    """Today's limits are used up but the decks still have unseen cards."""
    return any(d["new_ready"] for d in await db.decks_overview(uid, now) if scope in (0, d["id"]))


def learning_line(nxt, now, ping: bool = False) -> str:
    """'🌱 3 карточки на шаге обучения — вернутся через 8 мин' (or: it's time already)."""
    n = nxt["n"]
    if nxt["due"] <= now:
        when = "уже пора повторить"
    else:
        when = ("вернётся " if n % 10 == 1 and n % 100 != 11 else "вернутся ") + srs.fmt_when(nxt["due"], now)
        when += ", я напомню" if ping else ""
    return f"🌱 {cards_word(n)} на шаге обучения — {when}"


def session_lines(st) -> list[str]:
    """What a session has done (time is the time spent on answers, not since the start)."""
    if not st["n"]:
        return []
    return [f"✅ {cards_word(st['n'])} за {srs.fmt_duration(st['ms'] / 1000)}",
            f"🎯 Вспомнил: {st['ok']} из {st['n']} ({round(100 * st['ok'] / st['n'])}%)"]


async def finish_session(bot, uid: int, s, query=None, finished: bool = False) -> None:
    now = srs.now_utc()
    await db.end_session(s["id"], now)
    st = await db.session_stats(s["id"])
    counts = await db.queue_counts(uid, s["scope"], now)
    reviews_left = counts["review"] + counts["learning"]
    left = reviews_left + (0 if s["reviews_only"] else counts["new"])
    if not reviews_left and not counts["new"]:
        title = "🎉 <b>На сегодня всё!</b>"
    elif s["reviews_only"] and not reviews_left:
        title = "🎉 <b>Повторения готовы</b>"
    elif finished:
        title = "✅ <b>Пока всё</b>"
    else:
        title = "⏹ <b>Сессия завершена</b>"
    lines = [title, ""] + session_lines(st)
    if st["n"]:
        alog.event(f"📖 [{uid}] Сессия: {st['n']} карт., вспомнил {st['ok']}")
    cur, best = await db.streak(uid, now)
    if cur:
        lines.append(f"🔥 Серия: {plural(cur, 'день', 'дня', 'дней')}" + (" — рекорд!" if cur >= best and cur > 1 else ""))
    nxt = await db.next_learning_due(uid, now)
    if nxt and nxt["n"] and nxt["due"] > now:
        ping = nxt["due"] - now < NUDGE_WINDOW and await reminders_allowed(uid, nxt["due"])  # see idle_job
        lines.append(learning_line(nxt, now, ping))
    fc = await db.forecast(uid, now, 2, s["scope"])
    if fc[1][1]:
        lines.append(f"📅 Завтра: {cards_word(fc[1][1])} на повторение")
    rows = []
    if left:
        rows.append([(f"▶️ Продолжить · {left}", KEEP + continue_data(s))])
    elif counts["new"]:
        rows.append([(f"🆕 Новые · {counts['new']}", f"{KEEP}st:{s['scope']}")])
    elif await more_new_possible(uid, s["scope"], now):
        rows.append([(MORE_NEW_BUTTON, f"{KEEP}more:{s['scope']}")])
    rows.append([("🏠 Меню", f"{KEEP}h"), ("📊 Статистика", f"{KEEP}stats")])
    await show(bot, uid, "\n".join(lines), kb(*rows), query=query)
    # the session summary stays in the chat as a record: the next screen is a new message
    await db.set_user(uid, screen_msg_id=None)


async def reminders_allowed(uid: int, at) -> bool:
    """The user hasn't turned reminders off and `at` falls within the reminder hours."""
    user = await db.get_user(uid)
    return bool(user and user["notify"]) and NOTIFY_HOURS[0] <= at.astimezone(srs.TZ).hour < NOTIFY_HOURS[1]


async def pause_session(bot, s, now) -> None:
    """Nobody has touched the session for IDLE_PAUSE: the card on screen turns into a summary of what was done
    (it stays in the chat); the session goes on from there today."""
    uid = s["user_id"]
    st = await db.session_stats(s["id"])
    user = await db.get_user(uid)
    if not st["n"] or not s["card_msg_id"] or user["screen_msg_id"] != s["card_msg_id"]:
        await db.update_session(s["id"], paused=True)  # nothing to sum up, or the card is not on screen
        return
    counts = await db.queue_counts(uid, s["scope"], now, s["reviews_only"])
    left = counts["review"] + counts["learning"] + counts["new"]
    lines = ["⏸ <b>Пауза</b>", ""] + session_lines(st)
    nxt = await db.next_learning_due(uid, now)
    if nxt and nxt["n"]:
        lines.append(learning_line(nxt, now))
    rows = [[(f"▶️ Продолжить · {left}", KEEP + continue_data(s))] if left else [], [("🏠 Меню", f"{KEEP}h")]]
    msg_id = await show(bot, uid, "\n".join(lines), kb(*rows))
    await db.set_user(uid, screen_msg_id=None)  # the summary stays in the chat
    await db.update_session(s["id"], paused=True, card_id=None, summary_msg_id=msg_id)
    alog.event(f"⏸ [{uid}] Сессия на паузе: {st['n']} карт., вспомнил {st['ok']}")


async def nudge(bot, s, waiting: int) -> None:
    """Learning steps are due and the user has walked away: one reminder per session."""
    uid = s["user_id"]
    await db.update_session(s["id"], nudged=True)
    now = srs.now_utc()
    if not permitted(uid) or not await reminders_allowed(uid, now):
        return
    counts = await db.queue_counts(uid, s["scope"], now, s["reviews_only"])
    n = counts["review"] + counts["learning"] + counts["new"]
    verb = "ждёт" if waiting % 10 == 1 and waiting % 100 != 11 else "ждут"
    await show(bot, uid, f"⏰ <b>{cards_word(waiting)} {verb} следующего шага</b>",
               kb([(f"▶️ Продолжить · {n}", continue_data(s))], [("🏠 Меню", "h")]), new=True)
    alog.event(f"⏰ [{uid}] Напоминание о шаге обучения: {waiting} карт.")


async def idle_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Every minute: pause abandoned sessions, nudge learning steps that wait, end old unfinished sessions."""
    now = srs.now_utc()
    for s in await db.idle_sessions(now - IDLE_PAUSE):
        async with lock(s["user_id"]):
            s = await db.get_session(s["id"])  # the user may have come back meanwhile
            if s["ended_at"] or s["paused"] or s["last_at"] >= now - IDLE_PAUSE:
                continue
            try:
                await pause_session(context.bot, s, now)
            except TelegramError as e:
                log.warning("Pausing session %s failed: %s", s["id"], e)
                await db.update_session(s["id"], paused=True)
    for s in await db.sessions_to_nudge(now, NUDGE_AFTER, NUDGE_WINDOW):
        if not s["waiting"]:
            continue
        async with lock(s["user_id"]):
            try:
                await nudge(context.bot, s, s["waiting"])
            except Forbidden:
                await db.set_user(s["user_id"], notify=False)
            except TelegramError as e:
                log.warning("Nudge for session %s failed: %s", s["id"], e)
    await db.close_stale_sessions(now - STALE_SESSION)


# ---------- voice ----------

LANGS = [("pt-BR", "🇧🇷"), ("en-US", "🇺🇸"), ("en-GB", "🇬🇧"), ("es-ES", "🇪🇸"), ("de-DE", "🇩🇪"),
         ("fr-FR", "🇫🇷"), ("it-IT", "🇮🇹")]
LANG_FLAG = dict(LANGS)
VOICES = {  # Microsoft Edge neural voices (edge-tts): free, no key needed
    "pt-BR": "pt-BR-FranciscaNeural", "en-US": "en-US-JennyNeural", "en-GB": "en-GB-SoniaNeural",
    "es-ES": "es-ES-ElviraNeural", "de-DE": "de-DE-KatjaNeural", "fr-FR": "fr-FR-DeniseNeural",
    "it-IT": "it-IT-ElsaNeural",
}


async def synthesize(text: str, voice: str) -> tuple[bytes, bytes]:
    """Text → (OGG/Opus for a Telegram voice message, the MP3 it was made from)."""
    import edge_tts

    mp3 = bytearray()

    async def collect():
        async for chunk in edge_tts.Communicate(text, voice, rate="-10%").stream():
            if chunk["type"] == "audio":
                mp3.extend(chunk["data"])

    await asyncio.wait_for(collect(), 30)
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-i", "pipe:0", "-c:a", "libopus", "-b:a", "32k",
        "-ac", "1", "-f", "ogg", "pipe:1",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    ogg, err = await asyncio.wait_for(proc.communicate(bytes(mp3)), 30)
    if proc.returncode or not ogg:
        raise RuntimeError(f"ffmpeg: {err.decode(errors='replace')[:300]}")
    return ogg, bytes(mp3)


async def speak(bot, uid: int, card_id: int):
    """🔊: the word and its examples as a voice message under the card (made once, then reused)."""
    c = await db.get_card(uid, card_id)
    voice = VOICES.get(c["lang"] or "") if c else None
    if not voice:
        return "🔇 Озвучка выключена в настройках колоды"
    text = srs.speech_text(c["note_front"], c["extra"])
    if not text:
        return "🔇 Тут нечего озвучить"
    key = hashlib.sha1(f"{voice}\n{text}".encode()).hexdigest()
    try:
        file_id = await db.voice_file(key)
        if file_id:
            msg = await bot.send_voice(uid, file_id, disable_notification=True)
        else:
            await bot.send_chat_action(uid, ChatAction.RECORD_VOICE)
            ogg, mp3 = await synthesize(text, voice)
            try:
                msg = await bot.send_voice(uid, ogg, filename="voice.ogg", disable_notification=True)
                await db.save_voice(key, msg.voice.file_id)
            except BadRequest as e:
                if "VOICE_MESSAGES_FORBIDDEN" not in str(e).upper():
                    raise
                # the user doesn't take voice messages: an audio file sounds the same
                msg = await bot.send_audio(uid, mp3, filename="word.mp3", title=short(text, 60),
                                           disable_notification=True)
    except Exception as e:  # network, the voice service, ffmpeg: no sound is better than an error screen
        log.warning("Voice for card %s failed: %r", card_id, e)
        return "🔇 Не получилось озвучить — попробуй позже"
    await db.set_user(uid, voice_msg_id=msg.message_id)
    return None


# ---------- personal FSRS parameters ----------

OPT_MIN_REVIEWS = 1000  # fewer answers can't tell this user's memory from the average one
OPT_GROWTH = 1.2  # refit once the history has grown by a fifth


async def optimize_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Nightly: fit FSRS to each user's own answers (the Rust optimizer of fsrs-rs). The new parameters are
    kept only if they predict the user's answers better than the ones in use."""
    for u in await db.users_for_optimization(OPT_MIN_REVIEWS):
        if u["fsrs_reviews"] and u["n"] < u["fsrs_reviews"] * OPT_GROWTH:
            continue
        try:
            items = srs.training_items(await db.review_history(u["id"]))
            params, before, after = await asyncio.to_thread(srs.fit, items, u["fsrs_params"])
        except Exception:
            log.exception("FSRS optimization for %s failed", u["id"])
            continue
        better = after < before
        await db.set_user(u["id"], fsrs_reviews=u["n"], **({"fsrs_params": params} if better else {}))
        alog.event(f"🧮 [{u['id']}] FSRS по {u['n']} ответам: log loss {before:.4f} → {after:.4f}"
                   + (" — применено" if better else " — оставлено как было"))


# ---------- statistics and settings ----------

def heatmap(activity: dict, today) -> list[str]:
    """Four weeks of activity, Monday first: ⬜ nothing, 🟨 a little, 🟩 a proper session."""
    start = today - timedelta(days=today.weekday() + 21)
    lines = [" ".join(WEEKDAYS)]
    for w in range(4):
        cells = []
        for i in range(7):
            day = start + timedelta(days=w * 7 + i)
            n = activity.get(day, 0)
            cells.append("▫️" if day > today else "🟩" if n >= 20 else "🟨" if n else "⬜")
        lines.append(" ".join(cells))
    return lines


DAYS_TITLE = "📖 <b>По дням</b>: 🆕 выучил · 🔁 повторил"


def day_lines(days, today) -> list[str]:
    out = []
    for r in days:
        ago = (today - r["day"]).days
        name = "Сегодня" if ago == 0 else "Вчера" if ago == 1 else f"{WEEKDAYS[r['day'].weekday()]} {r['day']:%d.%m}"
        out.append(f"{name}: 🆕 {r['learned']} · 🔁 {r['reviewed']}")
    return out


async def days_screen(uid: int, page: int):
    days = await db.daily_words(uid)
    pages = max(1, -(-len(days) // DAYS_PAGE))
    page = min(page, pages - 1)  # the list may have shrunk: a deck deleted takes its answers along
    lines = [DAYS_TITLE, ""] + day_lines(days[page * DAYS_PAGE:(page + 1) * DAYS_PAGE], srs.day_of(srs.now_utc()))
    nav = [("◀️", f"days:{(page - 1) % pages}"), (f"{page + 1}/{pages}", "noop"), ("▶️", f"days:{(page + 1) % pages}")]
    return "\n".join(lines), kb(nav if pages > 1 else [], [("📊 Статистика", "stats"), ("🏠 Меню", "h")])


async def stats_screen(uid: int):
    now = srs.now_utc()
    today_day = srs.day_of(now)
    decks = await db.decks_overview(uid, now)
    cur, best = await db.streak(uid, now)
    today = await db.today_stats(uid, now)
    tr = await db.true_retention(uid, now, 30)
    mem = avg_memory(await db.memory_cards(uid), now)
    act = await db.daily_activity(uid, now, 28)
    days = await db.daily_words(uid)
    sums = {k: sum(d[k] for d in decks) for k in ("total", "new", "learning", "review", "mature", "suspended")}
    lines = ["📊 <b>Статистика</b>", "",
             f"🔥 Серия: {plural(cur, 'день', 'дня', 'дней')} · рекорд {best}",
             f"📅 Сегодня: {answers_word(today['n'])} · {srs.fmt_duration(today['ms'] / 1000)}"]
    if today["n"]:
        lines[-1] += f" · вспомнил {round(100 * today['ok'] / today['n'])}%"
    if tr["n"] >= 10:  # like on the deck screen: a few answers say nothing yet
        lines.append(f"🎯 Реальная память за 30 дней: {round(100 * tr['ok'] / tr['n'])}% "
                     f"({plural(tr['n'], 'повторение', 'повторения', 'повторений')})")
    if mem is not None:
        lines.append(f"🧠 Средний шанс вспомнить сейчас: {srs.fmt_pct(mem)}")
    lines += ["", f"🗂 Карточек: {sums['total']}",
              f"🆕 новые {sums['new']} · 🌱 учатся {sums['learning']} · "
              f"🌿 молодые {sums['review'] - sums['mature']} · 🌳 выучены {sums['mature']}"]
    if days:
        lines += ["", DAYS_TITLE] + day_lines(days[:DAYS_ON_STATS], today_day)
    lines += ["", "🗓 <b>Активность за 4 недели</b>"] + heatmap(act, today_day)
    lines += ["", "📈 <b>Прогноз повторений</b>"] + forecast_lines(await db.forecast(uid, now, 7))
    user = await db.get_user(uid)
    if user["fsrs_params"]:
        lines += ["", "🧮 Алгоритм подстроен под твою память — по "
                      + plural(user["fsrs_reviews"], "ответу", "ответам", "ответам")]
    return "\n".join(lines), kb([("📖 Все дни", "days:0")] if len(days) > DAYS_ON_STATS else [], [("🏠 Меню", "h")])


async def preferred_hour(uid: int, now) -> int:
    hours = await db.review_hours(uid, now)
    if len(hours) < 20:
        return DEFAULT_STUDY_HOUR
    hour = Counter(hours).most_common(1)[0][0]
    return min(max(hour, NOTIFY_HOURS[0]), NOTIFY_HOURS[1] - 1)


async def settings_screen(uid: int):
    user = await db.ensure_user(uid)
    hour = await preferred_hour(uid, srs.now_utc())
    on = user["notify"]
    lines = [
        "⚙️ <b>Настройки</b>", "",
        f"🆕 Новых в день на все колоды: <b>{user['new_per_day']}</b>",
        f"🔔 Напоминания: <b>{'вкл' if on else 'выкл'}</b>"
        + (f" — раз в день около {hour}:00, если есть что повторить" if on else ""),
    ]
    mark = lambda n: ("✅ " if user["new_per_day"] == n else "") + str(n)  # noqa: E731
    return "\n".join(lines), kb([(mark(n), f"unew:{n}") for n in (10, 15, 20, 30, 50)],
                                [(("🔕 Выключить" if on else "🔔 Включить") + " напоминания", "notif")],
                                [("🏠 Меню", "h")])


async def search_screen(uid: int, query_text: str | None):
    if not query_text:
        modes[uid] = {"kind": "search"}
        return "🔍 <b>Поиск</b>\n\nПришли слово или его часть — найду по вопросу и ответу во всех колодах.", \
            kb([("🏠 Меню", "h")])
    rows_db = await db.search_cards(uid, query_text)
    now = srs.now_utc()
    lines = [f"🔍 «{esc(short(query_text, 40))}»: найдено {len(rows_db)}" + (" (первые 20)" if len(rows_db) == 20 else "")]
    if not rows_db:
        lines += ["", "Ничего. Чтобы добавить карточку, пришли её в виде <code>вопрос — ответ</code>."]
    rows = [[(f"{c['deck_emoji']} " + card_button(c, now), f"c:{c['id']}:-1")] for c in rows_db]
    modes[uid] = {"kind": "search"}
    rows.append([("🏠 Меню", "h")])
    return "\n".join(lines), kb(*rows)


async def quick_add_screen(uid: int, pairs, bad):
    decks = await db.decks_overview(uid, srs.now_utc())
    quick_stash[uid] = {"pairs": pairs, "bad": bad}
    preview = "\n".join(f"  • {esc(short(f, 30))} — {esc(short(b, 30))}" for f, b, *_ in pairs[:10])
    more = f"\n  …и ещё {len(pairs) - 10}" if len(pairs) > 10 else ""
    lines = [f"➕ <b>Добавить {cards_word(len(pairs))}?</b>", "", preview + more, "", "В какую колоду?"]
    rows = [[(deck_title(d), f"qa:{d['id']}")] for d in decks[:12]]
    rows += [[("📘 Новая колода", "dn"), ("✖️ Отмена", "h")]]
    return "\n".join(lines), kb(*rows)


# ---------- ready-made decks ----------

def load_catalog() -> dict[str, dict]:
    """catalog/*.json, keyed by file name; read on every request (small files, editable without a restart)."""
    out = {}
    for path in sorted(CATALOG_DIR.glob("*.json")):
        try:
            item = json.loads(path.read_text())
            out[path.stem] = item
        except (OSError, ValueError) as e:
            log.error("Bad catalog file %s: %s", path.name, e)
    return dict(sorted(out.items(), key=lambda kv: (kv[1].get("group", ""), kv[1].get("order", 0))))


async def catalog_screen(uid: int):
    cat = load_catalog()
    lines = ["📦 <b>Готовые колоды</b>"]
    rows, group = [], None
    for key, item in cat.items():
        if item.get("group") != group:
            group = item.get("group")
            lines += ["", f"<b>{esc(group)}</b>"]
        have = await db.deck_by_source(uid, key)
        lines.append(f"{item['emoji']} {esc(item['name'])} — {cards_word(len(item['cards']))}" + (" ✅" if have else ""))
        rows.append([(("✅ " if have else "") + f"{item['emoji']} {item['name']}", f"cv:{key}")])
    if not cat:
        lines += ["", "Пока пусто."]
    rows.append([("⬅️ Назад", "h")])
    return "\n".join(lines), kb(*rows)


async def catalog_item_screen(uid: int, key: str):
    item = load_catalog().get(key)
    if not item:
        return await catalog_screen(uid)
    have = await db.deck_by_source(uid, key)
    sample = "\n".join(f"  • {esc(f)} — {esc(b)}" for f, b, *_ in item["cards"][:8])
    lines = [f"{item['emoji']} <b>{esc(item['name'])}</b> · {cards_word(len(item['cards']))}", "",
             esc(item.get("description", "")), "", sample, "  …"]
    if item.get("reverse"):
        lines += ["", "🗣 Сначала узнаёшь слово, а когда оно закрепится — вспоминаешь его сам, по переводу."]
    rows = [[("📖 Открыть колоду", f"d:{have['id']}")] if have else [("➕ Добавить себе", f"cadd:{key}")],
            [("⬅️ Каталог", "cat")]]
    return "\n".join(lines), kb(*rows)


async def import_catalog_deck(uid: int, key: str) -> tuple[int | None, str]:
    """Copy a catalog deck to the user. Returns (deck id, problem)."""
    item = load_catalog().get(key)
    if not item:
        return None, "Колода не найдена"
    if have := await db.deck_by_source(uid, key):
        return have["id"], ""
    if await db.count_decks(uid) >= MAX_DECKS:
        return None, f"Не больше {MAX_DECKS} колод"
    name = item["name"]
    if await db.deck_by_name(uid, name):
        name += " (готовая)"
    deck_id = await db.create_deck(uid, name, item["emoji"], source=key, reverse=bool(item.get("reverse")),
                                   new_per_day=int(item.get("new_per_day", 20)), source_cards=len(item["cards"]),
                                   lang=item.get("lang"))
    await add_pairs(uid, deck_id, [tuple(c) for c in item["cards"]])
    alog.event(f"📦 [{uid}] Добавлена готовая колода «{name}»")
    return deck_id, ""


async def sync_catalog(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Cards appended to a catalog deck reach everyone who already has it (they go after the old ones)."""
    for key, item in load_catalog().items():
        for d in await db.decks_from_source(key):
            if d["lang"] is None and item.get("lang"):  # voice for decks added before it existed
                await db.update_deck(d["user_id"], d["id"], lang=item["lang"])
            done = d["source_cards"] or 0
            if done >= len(item["cards"]):
                continue
            try:
                _, n = await add_pairs(d["user_id"], d["id"], [tuple(c) for c in item["cards"][done:]])
                await db.update_deck(d["user_id"], d["id"], source_cards=len(item["cards"]))
                log.info("Catalog %s: +%s cards to deck %s of %s", key, n, d["id"], d["user_id"])
            except Exception:
                log.exception("Catalog sync of deck %s failed", d["id"])


async def catalog_add(bot, uid: int, query, key: str):
    deck_id, problem = await import_catalog_deck(uid, key)
    if not deck_id:
        text, markup = await catalog_screen(uid)
        await show(bot, uid, text, markup, query=query)
        return f"⚠️ {problem}"
    text, markup = await deck_screen(uid, deck_id, "✅ Колода добавлена\n")
    await show(bot, uid, text, markup, query=query)
    return "📦 Добавлено"


# ---------- reminders ----------

async def notify_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    now = srs.now_utc()
    local = now.astimezone(srs.TZ)
    if not NOTIFY_HOURS[0] <= local.hour < NOTIFY_HOURS[1]:
        return
    for user in await db.all_users():
        uid = user["id"]
        if not permitted(uid) or not user["notify"]:
            continue
        try:
            await maybe_notify(context.bot, user, now, local)
        except Forbidden:
            log.warning("User %s blocked the bot, reminders off", uid)
            await db.set_user(uid, notify=False)
        except Exception:
            log.exception("Reminder for %s failed", uid)


async def maybe_notify(bot, user, now, local) -> None:
    uid = user["id"]
    if user["snooze_until"] and now < user["snooze_until"]:
        return
    s = await db.open_session(uid)
    if s and now - s["last_at"] < timedelta(minutes=30):
        return  # in the middle of a session
    last_rev = await db.last_review_at(uid)
    if last_rev and now - last_rev < timedelta(hours=2):
        return  # studied recently: they know
    gap = NOTIFY_GAP * min(3, 1 + user["notify_ignored"])
    if user["last_notified_at"] and now - user["last_notified_at"] < gap:
        return
    rows = await db.due_for_notification(uid, now)
    if not rows:
        return
    today = srs.day_of(now)
    overdue_days = max((today - srs.day_of(r["due"])).days for r in rows)
    slipping = sum(1 for r in rows if (srs.retrievability(r["stability"], r["last_review"], now) or 0)
                   < r["retention"] - 0.05)
    if len(rows) < NOTIFY_MIN_CARDS and overdue_days < 2:
        return
    urgent = len(rows) >= 30 or slipping >= 5 or overdue_days >= 2
    if local.hour < await preferred_hour(uid, now) and not urgent:
        return

    mem_now = avg_memory(rows, now)
    mem_later = avg_memory(rows, now + timedelta(days=3))
    # the reminder is about reviews and its button starts just them: the promised minutes are the real ones
    lines = [f"🧠 <b>Пора повторить: {cards_word(len(rows))}</b> · ≈{estimate_minutes(len(rows), 0)} мин"]
    if mem_now is not None:
        lines.append(f"Сейчас вспомнишь ≈{srs.fmt_pct(mem_now)}, через 3 дня без повторения — "
                     f"≈{srs.fmt_pct(mem_later)}")
    ignored = user["notify_ignored"] + 1 if user["last_notified_at"] and (
        not last_rev or last_rev < user["last_notified_at"]) else 0
    await show(bot, uid, "\n".join(lines),
               kb([(f"▶️ Повторить · {len(rows)}", "st:0:r")], [("⏰ Через 3 часа", "snooze"), ("🏠 Меню", "h")]),
               new=True)
    await db.set_user(uid, last_notified_at=now, notify_ignored=ignored)
    alog.event(f"🔔 Напоминание: {len(rows)} карт. (проигнорировано подряд: {ignored})")
    log.info("Reminder sent to %s: %d cards", uid, len(rows))


# ---------- handlers ----------

async def handle_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    global busy, last_activity
    if reject(update):
        return
    uid = update.effective_user.id
    cmd = update.message.text.split()[0].lstrip("/").split("@")[0]
    alog.event(f"⌨️ [{uid}] /{cmd}")
    busy += 1
    last_activity = time.monotonic()
    try:
        async with lock(uid):
            await delete(context.bot, uid, update.message.message_id)
            await db.ensure_user(uid)
            modes.pop(uid, None)
            if not PUBLIC and uid not in commands_set:
                # the menu can only be set once the user has opened the chat with the bot
                try:
                    await context.bot.set_my_commands(COMMANDS, scope=BotCommandScopeChat(uid))
                    commands_set.add(uid)
                except TelegramError as e:
                    log.warning("Commands for %s not set: %s", uid, e)
            if cmd == "learn":
                await show_next_new(context.bot, uid, await start_session(context.bot, uid, 0))
                return
            if cmd == "add":
                text, markup = await choose_deck_for_add(uid)
            elif cmd == "decks":
                text, markup = await decks_screen(uid)
            elif cmd == "stats":
                text, markup = await stats_screen(uid)
            else:
                text, markup = await home_screen(uid)
            await show(context.bot, uid, text, markup, new=True)
    finally:
        busy -= 1


async def show_next_new(bot, uid: int, s) -> None:
    """Start studying in a fresh message at the bottom of the chat."""
    user = await db.ensure_user(uid)
    await delete(bot, uid, user["screen_msg_id"])
    await db.set_user(uid, screen_msg_id=None)
    await show_next(bot, uid, s)


async def choose_deck_for_add(uid: int):
    decks = await db.decks_overview(uid, srs.now_utc())
    if not decks:
        modes[uid] = {"kind": "new_deck"}
        return new_deck_prompt()
    if len(decks) == 1:
        modes[uid] = {"kind": "add", "deck": decks[0]["id"], "count": 0}
        return await add_screen(uid, decks[0]["id"])
    rows = [[(deck_title(d), f"a:{d['id']}")] for d in decks] + [[("📘 Новая колода", "dn"), ("⬅️ Назад", "h")]]
    return "➕ <b>Куда добавляем?</b>", kb(*rows)


def new_deck_prompt():
    return ("📘 <b>Новая колода</b>\n\nКак назовём? Можно с эмодзи в начале: <code>🇬🇧 English</code>, "
            "<code>🧪 Химия</code>, <code>🇯🇵 Кандзи</code>."), kb([("✖️ Отмена", "h")])


def parse_emoji(name: str) -> tuple[str | None, str]:
    """'🇬🇧 English' -> ('🇬🇧', 'English'); 'English' -> (None, 'English')."""
    first, _, rest = name.partition(" ")
    if rest.strip() and not any(ch.isalnum() for ch in first) and len(first) <= 8:
        return first, rest.strip()
    return None, name


def split_emoji(name: str, n_decks: int) -> tuple[str, str]:
    emoji, name = parse_emoji(name)
    return emoji or DECK_EMOJI[n_decks % len(DECK_EMOJI)], name


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    global busy, last_activity
    if reject(update):
        return
    uid = update.effective_user.id
    text = update.message.text.strip()
    busy += 1
    last_activity = time.monotonic()
    try:
        async with lock(uid):
            await db.ensure_user(uid)
            await delete(context.bot, uid, update.message.message_id)
            await route_text(context.bot, uid, text)
    finally:
        busy -= 1


async def route_text(bot, uid: int, text: str) -> None:
    mode = modes.get(uid, {})
    kind = mode.get("kind")
    alog.event(f"👤 [{uid} · {kind or '—'}] {short(text, 300)}")

    if kind is None:
        # text sent while a card is on screen is an answer to it
        s = await db.open_session(uid)
        if s and s["card_id"]:
            user = await db.get_user(uid)
            c = await db.get_card(uid, s["card_id"])
            if c and user["screen_msg_id"] == s["card_msg_id"]:
                t, markup = await study_screen(uid, s, c, reveal=True, typed=text)
                msg_id = await show(bot, uid, t, markup)
                await db.update_session(s["id"], card_msg_id=msg_id, last_at=srs.now_utc())
                return

    if kind == "add":
        deck_id = mode["deck"]
        if not await db.get_deck(uid, deck_id):
            modes.pop(uid, None)
        else:
            if mode.get("front"):
                result, n = await add_pairs(uid, deck_id, [(mode.pop("front"), text[: srs.MAX_SIDE])])
            else:
                pairs, bad = srs.parse_cards(text)
                if not pairs and len(bad) == 1:
                    mode["front"] = bad[0][: srs.MAX_SIDE]
                    t, markup = await add_screen(uid, deck_id)
                    await show(bot, uid, t, markup)
                    return
                result, n = await add_pairs(uid, deck_id, pairs, bad)
                if not pairs:
                    result = "❓ Не нашёл ни одной пары «вопрос — ответ». Раздели их тире, «|» или «;»."
            mode["result"] = result
            mode["count"] = mode.get("count", 0) + n
            t, markup = await add_screen(uid, deck_id)
            await show(bot, uid, t, markup)
            return

    if kind == "new_deck":
        name = " ".join(text.split())[:60]
        decks = await db.decks_overview(uid, srs.now_utc())
        emoji, name = split_emoji(name, len(decks))
        if await db.deck_by_name(uid, name):
            t, markup = new_deck_prompt()
            await show(bot, uid, f"⚠️ Колода «{esc(name)}» уже есть.\n\n" + t, markup)
            return
        if len(decks) >= MAX_DECKS:
            modes.pop(uid, None)
            t, markup = await decks_screen(uid)
            await show(bot, uid, f"⚠️ Не больше {MAX_DECKS} колод\n\n" + t, markup)
            return
        deck_id = await db.create_deck(uid, name, emoji)
        alog.event(f"📘 Создана колода «{emoji} {name}»")
        if mode.get("pairs"):
            modes.pop(uid, None)
            result, _ = await add_pairs(uid, deck_id, mode["pairs"], mode.get("bad") or [])
            t, markup = await deck_screen(uid, deck_id, result + "\n")
        else:
            modes[uid] = {"kind": "add", "deck": deck_id, "count": 0}
            t, markup = await add_screen(uid, deck_id)
        await show(bot, uid, t, markup)
        return

    if kind == "rename":
        name = " ".join(text.split())[:60]
        d = await db.get_deck(uid, mode["deck"])
        modes.pop(uid, None)
        if d:
            emoji, name = parse_emoji(name)
            await db.update_deck(uid, d["id"], name=name, emoji=emoji or d["emoji"])
            t, markup = await deck_settings_screen(uid, d["id"], "✅ Переименовано\n")
            await show(bot, uid, t, markup)
            return

    if kind == "edit":
        c = await db.get_card(uid, mode["card"])
        modes.pop(uid, None)
        if c:
            column = mode["column"]
            await db.update_note(uid, c["note_id"], column, text[: srs.MAX_SIDE])
            alog.event(f"✏️ Карточка {c['id']}: {column} = {short(text, 100)}")
            t, markup = await card_screen(uid, c["id"], mode["page"], "✅ Сохранено\n")
            await show(bot, uid, t, markup)
            return

    if kind == "search" and not srs.parse_cards(text)[0]:
        t, markup = await search_screen(uid, text[:100])
        await show(bot, uid, t, markup)
        return

    # no mode: a "question — answer" list is offered for adding, anything else is a search
    pairs, bad = srs.parse_cards(text)
    if pairs:
        t, markup = await quick_add_screen(uid, pairs, bad)
    else:
        t, markup = await search_screen(uid, text[:100])
    await show(bot, uid, t, markup)


async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    global busy, last_activity
    if reject(update):
        return
    uid = update.effective_user.id
    doc = update.message.document
    busy += 1
    last_activity = time.monotonic()
    try:
        async with lock(uid):
            await db.ensure_user(uid)
            name = (doc.file_name or "").lower()
            await delete(context.bot, uid, update.message.message_id)
            if not name.endswith((".txt", ".csv", ".tsv")) or (doc.file_size or 0) > MAX_FILE:
                t, markup = await home_screen(uid, "⚠️ Принимаю списки карточек в .txt, .csv или .tsv до 1 МБ\n")
                await show(context.bot, uid, t, markup)
                return
            raw = bytes(await (await doc.get_file()).download_as_bytearray())
            content = raw.decode("utf-8-sig", errors="replace")
            pairs, bad = parse_table(content) if name.endswith((".csv", ".tsv")) else srs.parse_cards(content)
            alog.event(f"📎 Файл {doc.file_name}: {len(pairs)} карточек")
            mode = modes.get(uid, {})
            if mode.get("kind") == "add" and await db.get_deck(uid, mode["deck"]):
                mode.pop("front", None)
                result, n = await add_pairs(uid, mode["deck"], pairs, bad)
                mode["result"] = result
                mode["count"] = mode.get("count", 0) + n
                t, markup = await add_screen(uid, mode["deck"])
            elif pairs:
                t, markup = await quick_add_screen(uid, pairs, bad)
            else:
                t, markup = await home_screen(uid, "❓ В файле не нашлось пар «вопрос — ответ»\n")
            await show(context.bot, uid, t, markup)
    finally:
        busy -= 1


def parse_table(content: str):
    try:
        dialect = csv.Sniffer().sniff(content[:4096], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    pairs, bad = [], []
    for row in csv.reader(io.StringIO(content), dialect):
        row = [x.strip() for x in row]
        if len(row) >= 2 and row[0] and row[1]:
            extra = row[2] if len(row) > 2 else ""
            pairs.append((row[0][: srs.MAX_SIDE], row[1][: srs.MAX_SIDE], extra[: srs.MAX_SIDE]))
        elif any(row):
            bad.append(" ".join(row))
    return pairs, bad


async def handle_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    global busy, last_activity
    query = update.callback_query
    if reject(update):
        return  # no query.answer(): stay silent, like a dead bot
    uid = update.effective_user.id
    busy += 1
    last_activity = time.monotonic()
    label = next((b.text for row in (query.message.reply_markup.inline_keyboard if query.message.reply_markup else [])
                  for b in row if b.callback_data == query.data), query.data)
    alog.event(f"🔘 [{uid}] {label}")
    try:
        if query.data.startswith(KEEP):
            try:
                await query.message.edit_reply_markup(None)
            except TelegramError:
                pass
        async with lock(uid):
            await db.ensure_user(uid)
            toast = await route_button(context.bot, uid, query)
        try:
            if isinstance(toast, tuple):
                await query.answer(toast[0], show_alert=True)
            else:
                await query.answer(toast)
        except TelegramError:
            pass
    finally:
        busy -= 1


async def route_button(bot, uid: int, query):
    """Handle a button; returns the toast text (or (text,) for an alert)."""
    kind, *args = query.data.removeprefix(KEEP).split(":")
    ints = []
    for a in args:
        try:
            ints.append(int(a))
        except ValueError:
            ints.append(a)
    if kind not in ("noop", "sh", "r", "u", "tts"):
        modes.pop(uid, None)  # any navigation cancels a pending text input

    async def render(screen):
        text, markup = await screen
        await show(bot, uid, text, markup, query=query)

    if kind == "noop":
        return None
    if kind == "h":
        await render(home_screen(uid))
    elif kind == "dl":
        await render(decks_screen(uid))
    elif kind == "d":
        await render(deck_screen(uid, ints[0]))
    elif kind == "dn":
        stash = quick_stash.pop(uid, {})  # cards sent before the deck existed
        modes[uid] = {"kind": "new_deck", "pairs": stash.get("pairs"), "bad": stash.get("bad")}
        text, markup = new_deck_prompt()
        await show(bot, uid, text, markup, query=query)
    elif kind == "add":
        await render(choose_deck_for_add(uid))
    elif kind == "a":
        if not await db.get_deck(uid, ints[0]):
            await render(decks_screen(uid))
        else:
            modes[uid] = {"kind": "add", "deck": ints[0], "count": 0}
            await render(add_screen(uid, ints[0]))
    elif kind == "qa":
        return await quick_add(bot, uid, ints[0], query)
    elif kind == "cl":
        await render(cards_screen(uid, ints[0], ints[1]))
    elif kind == "c":
        await render(card_screen(uid, ints[0], ints[1]))
    elif kind == "ce":
        c = await db.get_card(uid, ints[0])
        if c:
            side = ints[1] if ints[1] in ("q", "a", "x") else "q"
            column = {"q": "front", "a": "back", "x": "extra"}[side]
            modes[uid] = {"kind": "edit", "card": c["id"], "column": column, "page": ints[2]}
            current = {"q": c["front"], "a": c["back"], "x": c["extra"] or "—"}[side]
            what = {"q": "вопроса", "a": "ответа", "x": "примера (показывается под ответом)"}[side]
            await show(bot, uid, f"✏️ <b>Новый текст {what}</b>\n\n"
                                 f"Сейчас: {esc(current)}\n\nПришли новый вариант сообщением.",
                       kb([("✖️ Отмена", f"c:{c['id']}:{ints[2]}")]), query=query)
    elif kind == "cs":
        c = await db.get_card(uid, ints[0])
        if c:
            await db.set_suspended(uid, c["id"], not c["suspended"])
            await render(card_screen(uid, c["id"], ints[1]))
            return "▶️ Снова в учёбе" if c["suspended"] else "⏸ На паузе: не будет показываться"
    elif kind == "cr":
        await db.reset_card(uid, ints[0])
        alog.event(f"♻️ Карточка {ints[0]} сброшена")
        await render(card_screen(uid, ints[0], ints[1]))
        return "♻️ Прогресс сброшен — карточка снова новая"
    elif kind == "cdel":
        c = await db.get_card(uid, ints[0])
        if c:
            await show(bot, uid, f"🗑 Удалить карточку?\n\n<b>{esc(c['front'])}</b> — {esc(c['back'])}",
                       kb([("🗑 Да, удалить", f"cdy:{c['id']}:{ints[1]}"), ("✖️ Нет", f"c:{c['id']}:{ints[1]}")]),
                       query=query)
    elif kind == "cdy":
        c = await db.get_card(uid, ints[0])
        if c:
            await db.delete_note(uid, c["note_id"])
            alog.event(f"🗑 Удалена карточка: {c['front']} — {c['back']}")
            await render(cards_screen(uid, c["deck_id"], max(ints[1], 0)))
            return "🗑 Удалено"
    elif kind == "ds":
        await render(deck_settings_screen(uid, ints[0]))
    elif kind == "dset":
        return await deck_setting(bot, uid, query, ints[0], ints[1], args[2])
    elif kind == "drn":
        d = await db.get_deck(uid, ints[0])
        if d:
            modes[uid] = {"kind": "rename", "deck": d["id"]}
            await show(bot, uid, f"✏️ Новое название для {esc(deck_title(d))}?\nМожно с эмодзи в начале.",
                       kb([("✖️ Отмена", f"ds:{d['id']}")]), query=query)
    elif kind == "ddel":
        d = next((x for x in await db.decks_overview(uid, srs.now_utc()) if x["id"] == ints[0]), None)
        if d:
            await show(bot, uid, f"🗑 Удалить колоду <b>{esc(deck_title(d))}</b> и все её {cards_word(d['total'])} "
                                 "вместе с историей?\nЭто необратимо.",
                       kb([("🗑 Да, удалить", f"ddy:{d['id']}"), ("✖️ Нет", f"ds:{d['id']}")]), query=query)
    elif kind == "ddy":
        d = await db.get_deck(uid, ints[0])
        if d:
            await db.delete_deck(uid, d["id"])
            alog.event(f"🗑 Удалена колода «{d['name']}»")
        await render(decks_screen(uid))
        return "🗑 Колода удалена"
    elif kind == "st":  # st:<scope>[:r|:n], r — reviews only (from a reminder), n — new words first
        mode = args[1] if len(args) > 1 else ""
        await show_next(bot, uid, await start_session(bot, uid, ints[0], mode == "r", mode == "n"), query)
    elif kind == "more":
        await db.add_extra_new(uid, srs.now_utc(), MORE_NEW)
        await show_next(bot, uid, await start_session(bot, uid, ints[0], new_first=True), query)
    elif kind == "sh":
        return await reveal(bot, uid, query, ints[0], ints[1])
    elif kind == "r":
        return await rate(bot, uid, query, ints[0], ints[1], ints[2])
    elif kind == "u":
        return await undo(bot, uid, query, ints[0])
    elif kind == "end":
        s = await db.open_session(uid)
        if s:
            await finish_session(bot, uid, s, query)
        else:
            await render(home_screen(uid))
    elif kind == "tts":
        return await speak(bot, uid, ints[0])
    elif kind == "stats":
        await render(stats_screen(uid))
    elif kind == "days":
        await render(days_screen(uid, ints[0]))
    elif kind == "set":
        await render(settings_screen(uid))
    elif kind == "notif":
        user = await db.get_user(uid)
        await db.set_user(uid, notify=not user["notify"], notify_ignored=0)
        await render(settings_screen(uid))
        return "🔔 Напоминания включены" if not user["notify"] else "🔕 Напоминания выключены"
    elif kind == "snooze":
        until = srs.now_utc() + timedelta(hours=3)
        await db.set_user(uid, snooze_until=until, last_notified_at=None, notify_ignored=0)
        local = until.astimezone(srs.TZ)
        if local.hour < NOTIFY_HOURS[0]:
            when = f"в {NOTIFY_HOURS[0]}:00"
        elif local.hour >= NOTIFY_HOURS[1]:
            when = f"завтра после {NOTIFY_HOURS[0]}:00"
        else:
            when = f"не раньше {local:%H:%M}"
        await show(bot, uid, f"⏰ Хорошо, напомню {when}",
                   kb([("▶️ Всё-таки повторить", "st:0:r"), ("🏠 Меню", "h")]), query=query)
    elif kind == "srch":
        await render(search_screen(uid, None))
    elif kind == "unew" and ints[0] in (10, 15, 20, 30, 50):
        await db.set_user(uid, new_per_day=ints[0])
        await render(settings_screen(uid))
        return f"🆕 Не больше {ints[0]} новых в день"
    elif kind == "cat":
        await render(catalog_screen(uid))
    elif kind == "cv":
        await render(catalog_item_screen(uid, args[0]))
    elif kind == "cadd":
        return await catalog_add(bot, uid, query, args[0])
    return None


async def quick_add(bot, uid: int, deck_id: int, query):
    stash = quick_stash.pop(uid, None)
    if not stash or not await db.get_deck(uid, deck_id):
        text, markup = await home_screen(uid)
        await show(bot, uid, text, markup, query=query)
        return "Список устарел — пришли его ещё раз"
    result, _ = await add_pairs(uid, deck_id, stash["pairs"], stash.get("bad") or [])
    text, markup = await deck_screen(uid, deck_id, result + "\n")
    await show(bot, uid, text, markup, query=query)
    return None


async def deck_setting(bot, uid: int, query, deck_id: int, key: str, value: str):
    d = await db.get_deck(uid, deck_id)
    if not d:
        return None
    toast = None
    if key == "new" and int(value) in (5, 10, 20, 30, 50):
        await db.update_deck(uid, deck_id, new_per_day=int(value))
        toast = f"🆕 {value} новых в день"
    elif key == "ret" and float(value) in (0.85, 0.9, 0.95):
        await db.update_deck(uid, deck_id, retention=float(value))
        toast = f"🎯 Цель {round(float(value) * 100)}% — новые интервалы с ближайшего ответа"
    elif key == "rev":
        await db.set_reverse(uid, deck_id, value == "1")
        toast = "🗣 Закрепившиеся слова — по переводу" if value == "1" else "🗣 Только узнавание"
    elif key == "lng" and (value in VOICES or value == "-"):
        await db.update_deck(uid, deck_id, lang="" if value == "-" else value)
        toast = f"🔊 Озвучка: {LANG_FLAG[value]}" if value in VOICES else "🔇 Без озвучки"
    elif key == "typ":
        await db.update_deck(uid, deck_id, typing=value == "1")
        toast = "✍️ Ответ вводом включён" if value == "1" else "✍️ Ответ вводом выключен"
    text, markup = await deck_settings_screen(uid, deck_id)
    await show(bot, uid, text, markup, query=query)
    return toast


async def reveal(bot, uid: int, query, scope: int, card_id: int):
    s = await db.open_session(uid)
    c = await db.get_card(uid, card_id)
    if not s or s["card_id"] != card_id or not c:
        return "Эта карточка уже неактуальна"
    text, markup = await study_screen(uid, s, c, reveal=True)
    msg_id = await show(bot, uid, text, markup, query=query)
    await db.update_session(s["id"], card_msg_id=msg_id, last_at=srs.now_utc())
    return None


async def rate(bot, uid: int, query, scope: int, card_id: int, rating: int):
    if rating not in (1, 2, 3, 4):
        return None
    s = await db.open_session(uid)
    if not s or s["card_id"] != card_id:
        if s and s["card_id"]:
            return "Эта карточка уже оценена"
        # the card stayed on screen after its session had ended: go on with a fresh one
        await show_next(bot, uid, await start_session(bot, uid, scope), query)
        return "Эта карточка устарела — вот следующая"
    c = await db.get_card(uid, card_id)
    if not c:
        await show_next(bot, uid, s, query)
        return None
    now = srs.now_utc()
    prod = srs.production(c)
    out = srs.preview(c, c["retention"], now)[rating]
    r_before = srs.retrievability(c["stability"], c["last_review"], now, prod, c["params"])
    duration = int(min((now - (s["shown_at"] or now)).total_seconds(), 600) * 1000)
    review_id = await db.apply_review(c, out, rating, now, duration, r_before, prod, s["id"])
    snapshot = {k: c[k] for k in ("id", "state", "step", "stability", "difficulty", "due", "last_review", "reps",
                                  "lapses", "prod")}
    undo_data = {"snapshot": {k: v.isoformat() if isinstance(v, datetime) else v for k, v in snapshot.items()},
                 "review": review_id, "rating": rating}
    await db.update_session(s["id"], card_id=None, last_at=now, undo=json.dumps(undo_data))
    await show_next(bot, uid, s, query, exclude=card_id)

    lapses = c["lapses"] + (1 if rating == 1 and c["state"] == 2 else 0)
    if rating == 1 and c["state"] == 2 and lapses >= srs.LEECH_LAPSES and lapses % 4 == 0:
        return (f"🩸 «{short(c['front'], 40)}» забыта уже {lapses} раз. Попробуй переписать карточку: "
                "короче, с примером или ассоциацией — найдёшь её в списке карточек.",)
    return f"{srs.RATING_LABEL[rating]} → {srs.fmt_when(out.due, now)}"


async def undo(bot, uid: int, query, scope: int):
    s = await db.open_session(uid)
    if not s or not s["undo"]:
        return "Нечего отменять"
    u = json.loads(s["undo"])
    snap = {k: datetime.fromisoformat(v) if k in ("due", "last_review") and v else v
            for k, v in u["snapshot"].items()}
    await db.undo_review(uid, snap, u["review"])
    now = srs.now_utc()
    await db.update_session(s["id"], undo=None, card_id=snap["id"], shown_at=now, last_at=now)
    s = await db.get_session(s["id"])
    c = await db.get_card(uid, snap["id"])
    if not c:
        await show_next(bot, uid, s, query)
        return None
    text, markup = await study_screen(uid, s, c, reveal=True)
    msg_id = await show(bot, uid, text, markup, query=query)
    await db.update_session(s["id"], card_msg_id=msg_id)
    return "↩️ Ответ отменён — оцени заново"


# ---------- errors ----------

last_error_notice = 0.0


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    global last_error_notice
    if update is None and isinstance(context.error, NetworkError) and not isinstance(context.error, BadRequest):
        log.warning("Network error, the library retries: %s", context.error)
        return
    log.error("Unhandled error", exc_info=context.error)
    if not isinstance(update, Update) or not is_allowed(update):
        return
    uid = update.effective_user.id
    alog.event(f"⚠️ [{uid}] Ошибка: {type(context.error).__name__}: {context.error}")
    try:
        text, markup = await home_screen(uid, "⚠️ Что-то пошло не так — попробуй ещё раз\n")
        await show(context.bot, uid, text, markup, new=True)
        if ADMIN_ID and time.monotonic() - last_error_notice >= 60:
            last_error_notice = time.monotonic()
            await context.bot.send_message(ADMIN_ID, f"⚠️ Ошибка в боте (пользователь {uid}): "
                                                     f"{type(context.error).__name__}: {str(context.error)[:500]}")
    except Exception:
        log.exception("Could not report the error")


# ---------- self-restart on code change ----------

def code_fingerprint() -> str:
    h = hashlib.sha256()
    for path in sorted(BOT_DIR.glob("*.py")) + [BOT_DIR / ".env"]:
        if path.exists():
            h.update(path.name.encode())
            h.update(path.read_bytes())
    return h.hexdigest()


STARTUP_FINGERPRINT = code_fingerprint()


change_seen = 0.0


async def maybe_restart(app: Application) -> bool:
    """Exit (systemd restarts us) if the code changed and nobody is in the middle of something.
    A public bot may always have someone active, so after 10 minutes it restarts at the first idle moment."""
    global STARTUP_FINGERPRINT, change_seen
    if busy or code_fingerprint() == STARTUP_FINGERPRINT:
        return False
    change_seen = change_seen or time.monotonic()
    if time.monotonic() - last_activity < 120 and time.monotonic() - change_seen < 600:
        return False
    try:
        for path in BOT_DIR.glob("*.py"):
            py_compile.compile(str(path), doraise=True)
    except py_compile.PyCompileError as e:
        log.error("New code does not compile, not restarting: %s", e)
        if ADMIN_ID:
            await app.bot.send_message(ADMIN_ID, f"⚠️ Код бота изменён, но содержит ошибку — перезапуск отменён:\n"
                                                 f"{e.msg[:3000]}")
        STARTUP_FINGERPRINT = code_fingerprint()
        change_seen = 0.0
        return False
    log.info("Code changed, restarting")
    # buttons are stateless and keep working after a restart, so a public bot restarts silently;
    # a private one tells its few users
    for user in ([] if PUBLIC else await db.all_users()):
        if not permitted(user["id"]) or not user["screen_msg_id"]:
            continue
        try:
            await delete(app.bot, user["id"], user["screen_msg_id"])
            msg = await app.bot.send_message(user["id"], "🔄 Бот обновляется — пара секунд…")
            await db.set_user(user["id"], screen_msg_id=None, restart_msg_id=msg.message_id)
        except TelegramError as e:
            log.warning("Restart notice to %s failed: %s", user["id"], e)
    os.kill(os.getpid(), 15)
    return True


async def periodic_check(context: ContextTypes.DEFAULT_TYPE) -> None:
    await maybe_restart(context.application)


commands_set: set[int] = set()
COMMANDS = [
    BotCommand("start", "🏠 Меню"),
    BotCommand("learn", "▶️ Учить"),
    BotCommand("add", "➕ Добавить карточки"),
    BotCommand("decks", "📚 Колоды"),
    BotCommand("stats", "📊 Статистика"),
]


async def on_startup(app: Application) -> None:
    await db.connect(DATABASE_URL)
    alog.cleanup()
    if PUBLIC:
        await app.bot.set_my_commands(COMMANDS)
    else:
        await app.bot.delete_my_commands()
        for uid in ALLOWED:
            try:
                await app.bot.set_my_commands(COMMANDS, scope=BotCommandScopeChat(uid))
                commands_set.add(uid)
            except TelegramError as e:
                log.warning("Commands for %s not set (has the user started the bot?): %s", uid, e)
    for user in await db.all_users():
        if user["restart_msg_id"] and permitted(user["id"]):
            try:
                await delete(app.bot, user["id"], user["restart_msg_id"])
                await db.set_user(user["id"], restart_msg_id=None)
                text, markup = await home_screen(user["id"], "✅ Бот обновлён\n")
                await show(app.bot, user["id"], text, markup, new=True)
            except TelegramError as e:
                log.warning("Startup message to %s failed: %s", user["id"], e)
    alog.event("🚀 Бот запущен")


async def on_shutdown(app: Application) -> None:
    await db.close()


def main() -> None:
    if not TOKEN or not DATABASE_URL:
        sys.exit(f"Set TELEGRAM_BOT_TOKEN and DATABASE_URL in {BOT_DIR / '.env'}")
    app = (Application.builder().token(TOKEN).concurrent_updates(True)
           .post_init(on_startup).post_shutdown(on_shutdown).build())
    app.add_handler(CommandHandler(["start", "learn", "add", "decks", "stats"], handle_command))
    app.add_handler(CallbackQueryHandler(handle_button))
    app.add_handler(MessageHandler(filters.UpdateType.MESSAGE & filters.TEXT & ~filters.COMMAND, handle_text))
    app.add_handler(MessageHandler(filters.UpdateType.MESSAGE & filters.Document.ALL, handle_document))
    app.add_error_handler(on_error)
    app.job_queue.run_repeating(periodic_check, interval=30, first=30)
    app.job_queue.run_repeating(notify_job, interval=900, first=60)
    app.job_queue.run_repeating(idle_job, interval=60, first=20)
    app.job_queue.run_repeating(sync_catalog, interval=3600, first=5)
    app.job_queue.run_daily(optimize_job, time=dtime(4, 30, tzinfo=srs.TZ))
    log.info("Bot started, %s", "public" if PUBLIC else f"allowed users: {sorted(ALLOWED)}")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
