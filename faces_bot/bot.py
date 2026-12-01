#!/usr/bin/env python3
"""A Telegram game that trains remembering names and faces.

The bot shows people (synthetic faces) with names, then asks who is who; levels add people, surnames and
jobs and teach the mnemonic method step by step; people met before come back after a day, three, a week.

The game logic lives in game.py and only changes the DB. Here every handler does the same three things:
record the user's action (one transaction), answer the button, then draw the current screen from the DB
(`refresh`). So a Telegram failure never loses or doubles an answer: the screen is simply drawn again.
"""

import asyncio
import hashlib
import html
import json
import logging
import os
import py_compile
import sys
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

import httpx
from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, Update
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TelegramError
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters
from telegram.request import HTTPXRequest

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

import activity_log  # noqa: E402
import content       # noqa: E402
import db            # noqa: E402
import game          # noqa: E402
import render        # noqa: E402

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0") or 0)   # numeric user ID: gets error reports, may use /stats
# Empty = public bot (the default). Numeric IDs separated by commas = private bot.
ALLOWED_IDS = {int(x) for x in os.environ.get("ALLOWED_USER_IDS", "").replace(" ", "").split(",") if x}
PUBLIC = not ALLOWED_IDS
RATE_LIMIT = (30, 10.0)          # at most 30 updates per 10 seconds per user
REMIND_IDLE = 23 * 3600          # a reminder comes about a day after the user's last visit
REMIND_MAX_MISS = 3              # reminders in a row left unanswered, after which the bot stops reminding
HTML = "HTML"

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("faces")

locks: dict[int, asyncio.Lock] = {}
running = 0                      # handlers in progress (self-restart waits for 0)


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
    """Private chats only; in a private bot — only the listed users."""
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


def esc(s) -> str:
    return html.escape(str(s))


def plural(n: int, one: str, few: str, many: str) -> str:
    n10, n100 = n % 10, n % 100
    if n10 == 1 and n100 != 11:
        return one
    if 2 <= n10 <= 4 and not 12 <= n100 <= 14:
        return few
    return many


def kb(rows) -> InlineKeyboardMarkup | None:
    if not rows:
        return None
    return InlineKeyboardMarkup([[InlineKeyboardButton(t, callback_data=d) for t, d in row] for row in rows])


# ---------- network failures ----------

class TgRequest(HTTPXRequest):
    """Repeats a failed Bot API call: requests from this server fail several times a day (connection reset,
    no answer in 5 s). Edits, deletions and get/set calls change nothing when repeated, so they are retried
    after any network error; a send — only if it surely did not reach Telegram (no connection), otherwise
    the user could get the message twice."""
    PAUSES = (0.5, 2.0)
    REPEATABLE = ("edit", "delete", "get", "set")
    NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)

    async def do_request(self, url: str, method: str, *args, **kwargs):
        name = url.rsplit("/", 1)[-1]          # the API method (the URL itself contains the token)
        for pause in (*self.PAUSES, None):
            try:
                return await super().do_request(url, method, *args, **kwargs)
            except NetworkError as e:          # transport errors only: BadRequest etc. come later
                safe = name.startswith(self.REPEATABLE) or isinstance(e.__cause__, self.NOT_SENT)
                if pause is None or not safe:
                    raise
                log.warning("%s: %s, retrying in %.1f s", name, e, pause)
                await asyncio.sleep(pause)


async def ack(query, text: str | None = None) -> None:
    """Answer a button press; if Telegram doesn't take it, go on — only the button's spinner runs longer."""
    try:
        await query.answer(text)
    except TelegramError as e:
        log.info("callback answer: %s", e)


async def delete_msg(bot, chat_id: int, msg_id: int | None) -> bool:
    """False only if Telegram could not be reached: the message may still be in the chat."""
    if not msg_id:
        return True
    try:
        await bot.delete_message(chat_id, msg_id)
    except (BadRequest, Forbidden):         # already gone, too old, the bot is blocked
        return True
    except TelegramError:
        return False
    return True


async def remove(bot, user_id: int, *msg_ids: int | None) -> None:
    """Delete messages from the chat. Those Telegram could not be reached for are remembered and removed
    together with the next ones: a photo with a name or a typed answer must not stay in the chat as a crib."""
    user = db.get_user(user_id)
    ids = dict.fromkeys([*json.loads(user["trash"]), *(m for m in msg_ids if m)])
    left = [m for m in ids if not await delete_msg(bot, user_id, m)]
    if left or user["trash"] != "[]":
        db.set_user(user_id, trash=json.dumps(left[-30:]))


# ---------- screens: built from the DB alone ----------

@dataclass
class Screen:
    text: str
    rows: list = field(default_factory=list)      # [[(label, callback_data), ...], ...]
    face: str | None = None                       # one face
    faces: list[str] | None = None                # four faces in a grid


WELCOME = ("👋 <b>Имена и лица</b>\n\n"
           "Покажу людей — запомни, как их зовут, потом проверю. С каждым уровнем людей больше, "
           "а я подсказываю приёмы мнемонистов.\n\n"
           "Знакомые возвращаются через день, три, неделю — как в жизни.\n\n"
           "<i>Лица нарисованы нейросетью: таких людей нет.</i>")
DOT = {"g": "🟢", "y": "🟡", "r": "🔴"}


def level_desc(level: int) -> str:
    n, fields, _, _ = content.LEVELS[level - 1]
    return f"{n} {plural(n, 'человек', 'человека', 'человек')} · {content.FIELD_WORDS[fields]}"


def dots(st: dict) -> str:
    return "".join(DOT[m] for m in st["marks"]) + "⚪️" * (st["total"] - len(st["marks"]))


def job_label(job: str) -> str:
    return f"{job} {content.JOBS.get(job, '')}".strip()


def menu_screen(user) -> Screen:
    user_id, ui = user["user_id"], user["ui"]
    met, _ = db.people_stats(user_id, game.FIRM_BOX)
    if not met and user["level"] == 1:
        return Screen(WELCOME, [[("▶️ Начать", f"m:{ui}:play")]])
    level = game.level_of(user)
    head = "🏆 Все уровни пройдены" if user["level"] > content.MAX_LEVEL else f"🏅 Уровень {level}"
    rows = [[("▶️ Играть", f"m:{ui}:play")]]
    due = db.due_count(user_id, time.time())
    if due:
        rows.append([(f"🔁 Знакомые · {due}", f"m:{ui}:review")])
    rows.append([("📊 Прогресс", f"m:{ui}:progress"), ("🎓 Метод", f"m:{ui}:method")])
    return Screen(f"🧠 <b>Имена и лица</b>\n\n{head} · {level_desc(level)}", rows)


def progress_screen(user) -> Screen:
    user_id, ui = user["user_id"], user["ui"]
    now = time.time()
    met, firm = db.people_stats(user_id, game.FIRM_BOX)
    stars = sum(json.loads(user["stars"]).values())
    passed = min(user["level"] - 1, content.MAX_LEVEL)
    lines = ["📊 <b>Прогресс</b>", "",
             f"🏅 Пройдено уровней: {passed} из {content.MAX_LEVEL}" + (f" · ⭐ {stars}" if stars else ""),
             f"👥 Знакомых: {met}" + (f" · 🌳 твёрдо помню: {firm}" if firm else "")]
    share, n = db.accuracy(user_id, now - 7 * 86400)
    if n:
        lines.append(f"🎯 Точность за неделю: {round(share * 100)}%")
    if user["streak"] > 1:
        lines.append(f"🔥 Дней подряд: {user['streak']}")
    due = db.due_count(user_id, now)
    nxt = db.next_due(user_id)
    if not due and nxt:
        left = nxt - now
        when = f"{max(1, round(left / 60))} мин" if left < 3600 else f"{round(left / 3600)} ч" if left < 86400 \
            else f"{round(left / 86400)} дн."
        lines.append(f"🔁 Знакомые вернутся через {when}")
    on = bool(user["remind"])
    lines += ["", "🔔 Напоминаю о знакомых" if on else "🔕 Не напоминаю о знакомых"]
    rows = [[(("✅ " if on else "") + "🔔 Напоминать", f"s:{ui}:on"),
             (("" if on else "✅ ") + "🔕 Не надо", f"s:{ui}:off")],
            [("🏠 Меню", f"m:{ui}:menu")]]
    return Screen("\n".join(lines), rows)


def method_screen(user) -> Screen:
    seen = set(json.loads(user["lessons"]))
    parts = ["🎓 <b>Метод</b>"]
    locked = 0
    for k, (level, (title, text)) in enumerate(content.LESSONS.items(), 1):
        if level in seen or level < user["level"]:
            parts.append(f"<b>{k}. {title}</b>\n{text}")
        else:
            locked += 1
    if locked:
        parts.append(f"🔒 Ещё {locked} — на следующих уровнях")
    return Screen("\n\n".join(parts), [[("🏠 Меню", f"m:{user['ui']}:menu")]])


def result_screen(user, rnd) -> Screen:
    user_id, ui = user["user_id"], user["ui"]
    res = json.loads(rnd["result"])
    pct = round(res["share"] * 100)
    marks = "".join(DOT[m] for m in res["marks"])
    play = "▶️ Играть"
    if res["kind"] == "level":
        level = res["level"]
        if res["passed"]:
            lines = [f"{'⭐' * res['stars']} <b>Уровень {level}</b> · {pct}%", marks]
            unlocked = res.get("unlocked")
            if unlocked and unlocked <= content.MAX_LEVEL:
                lines += ["", f"🔓 Уровень {unlocked} · {level_desc(unlocked)}"]
            elif unlocked:
                lines += ["", "🏆 Все уровни пройдены"]
            if user["level"] <= content.MAX_LEVEL:
                play = f"▶️ Уровень {user['level']}"
        else:
            lines = [f"<b>Уровень {level}</b> · {pct}%", marks, "", f"Для перехода нужно {round(game.PASS * 100)}%"]
            play = "🔄 Ещё раз"
        if res.get("first"):
            lines += ["", "🔁 Эти люди ещё вернутся в «Знакомые» — проверю, помнишь ли их"]
    else:
        lines = [f"🔁 <b>Знакомые</b> · {pct}%", marks]
    rows = [[(play, f"m:{ui}:play")]]
    due = db.due_count(user_id, time.time())
    if due:
        rows.append([(f"🔁 Знакомые · {due}", f"m:{ui}:review")])
    rows.append([("🏠 Меню", f"m:{ui}:menu")])
    return Screen("\n".join(lines), rows)


def round_screen(user, rnd) -> Screen:
    user_id, ui = user["user_id"], user["ui"]
    st = json.loads(rnd["state"])
    phase = st["phase"]
    if phase == "lesson":
        title, text = content.LESSONS[rnd["level"]]
        return Screen(f"🎓 <b>{title}</b>\n\n{text}", [[("▶️ Дальше", f"go:{ui}:")]])
    people = db.get_people(st["people"], user_id)
    hints = rnd["kind"] == "review" or (rnd["level"] or 0) >= 3      # the "image" trick is taught at level 3

    if phase == "learn":
        p = people[st["people"][st["i"]]]
        lines = [f"<b>{esc(game.full_name(p))}</b>"]
        if p["job"]:
            lines.append(job_label(p["job"]))
        if p["note"]:
            lines += ["", f"💭 {esc(p['note'])}"]
        if st["hint"]:
            lines += ["", *("💡 " + line for line in game.hint_for(p).split("\n"))]
        n = len(st["people"])
        row = [("💡", f"hint:{ui}:")] if hints and not st["hint"] else []
        row.append((f"▶️ {st['i'] + 1}/{n}" if st["i"] < n - 1 else "🎯 Проверка", f"next:{ui}:"))
        return Screen("\n".join(lines), [row], face=p["face"])

    q = st["q"]
    p = people[q["pid"]]
    head = ("🔁 " if q["retry"] else "") + dots(st)

    if phase == "quiz":
        if rnd["kind"] == "review" and not q["retry"] and p["seen_at"]:
            head += f"\n🕰 {game.ago(p['seen_at'])}"
        if q["t"] == "face":
            ask = f"Кто здесь <b>{p['job']}</b>?" if q.get("by") == "job" else f"Где <b>{esc(game.full_name(p))}</b>?"
            shown = db.get_people(q["faces"], user_id)        # may include people met in earlier rounds
            n = len(q["faces"])
            rows = [[(str(k + 1), f"a:{ui}:{k}") for k in range(i, min(i + 2, n))] for i in range(0, n, 2)]
            return Screen(f"{head}\n{ask}", rows, faces=[shown[pid]["face"] for pid in q["faces"]])
        step = q["steps"][q["step"]]
        opts = q["opts"].get(step)
        if step == "job":
            rows = [[(job_label(o), f"a:{ui}:{k}") for k, o in enumerate(opts)][i:i + 2] for i in range(0, len(opts), 2)]
            return Screen(f"{head}\n💼 Профессия?", rows, face=p["face"])
        if opts:
            rows = [[(o, f"a:{ui}:{k}") for k, o in enumerate(opts)][i:i + 2] for i in range(0, len(opts), 2)]
            return Screen(head, rows, face=p["face"])
        ask = "✍️ Имя и фамилия?" if step == "full" else "✍️ Имя?"
        return Screen(f"{head}\n{ask}", [[("🤷 Не помню", f"dk:{ui}:")]], face=p["face"])

    # phase == "fix": the right answer after a mistake
    got = q["got"]
    lines = [head]
    if q["t"] == "face":
        lines.append(f"❌ <b>{p['job']}</b> — это {esc(game.full_name(p))}" if q.get("by") == "job"
                     else f"❌ Вот <b>{esc(game.full_name(p))}</b>")
    else:
        value = {"name": p["name"], "surname": p["surname"], "job": job_label(p["job"]) if p["job"] else ""}
        for f in ("name", "surname", "job"):
            if f in got:
                lines.append(f"✅ {value[f]}" if got[f] else f"❌ <b>{value[f]}</b>")
        said = ", ".join(s for s in q["said"] if s != "—")
        if said:
            lines.append(f"<i>твой ответ: {esc(said)}</i>")
    if p["note"]:
        lines += ["", f"💭 {esc(p['note'])}"]
    elif hints and not (got.get("name", True) and got.get("surname", True) and got.get("face", True)):
        lines += ["", *("💡 " + line for line in game.hint_for(p).split("\n"))]
    return Screen("\n".join(lines), [[("▶️ Дальше", f"ok:{ui}:")]], face=p["face"])


def screen_for(user) -> Screen:
    """What the user should see now."""
    user_id = user["user_id"]
    if user["view"] == "round":
        rnd = game.current_round(user)
        if rnd:
            return round_screen(user, rnd)
        user = db.get_user(user_id)          # the round was closed as abandoned: the view and ui changed
    if user["view"] == "result":
        rnd = db.get_round(user["view_arg"], user_id) if user["view_arg"] else None
        if rnd and rnd["result"]:
            return result_screen(user, rnd)
    if user["view"] == "progress":
        return progress_screen(user)
    if user["view"] == "method":
        return method_screen(user)
    return menu_screen(user)


# ---------- showing a screen ----------

def _photo(scr: Screen) -> bytes:
    if scr.faces:
        return render.collage([game.FACES_DIR / f"{f}.jpg" for f in scr.faces])
    return (game.FACES_DIR / f"{scr.face}.jpg").read_bytes()


def _remember_file(scr: Screen, message) -> None:
    """Telegram keeps an uploaded photo: next time it is sent by its id, which is much faster."""
    if scr.face and getattr(message, "photo", None):
        db.save_file_id(scr.face, message.photo[-1].file_id)


async def present(bot, user, scr: Screen, new: bool = False, cache: bool = True) -> None:
    """Edit the screen message in place when its kind (text / photo) matches, else replace the message."""
    user_id = user["user_id"]
    msg_id, kind = user["screen_msg"], user["screen_kind"]
    markup = kb(scr.rows)
    if user["trash"] != "[]":
        await remove(bot, user_id)
    if scr.face or scr.faces:
        file_id = db.file_id(scr.face) if scr.face and cache else None
        photo = file_id or await asyncio.to_thread(_photo, scr)
        try:
            if msg_id and kind == "photo" and not new:
                try:
                    m = await bot.edit_message_media(
                        chat_id=user_id, message_id=msg_id, reply_markup=markup,
                        media=InputMediaPhoto(photo, caption=scr.text, parse_mode=HTML))
                    _remember_file(scr, m)
                    return
                except BadRequest as e:
                    if "not modified" in str(e):          # a repeated edit that had already gone through
                        return
                    if file_id:
                        raise
                    log.info("edit_media failed, resending: %s", e)
            await remove(bot, user_id, msg_id)
            db.set_user(user_id, screen_msg=None, screen_kind=None)
            m = await bot.send_photo(user_id, photo, caption=scr.text, parse_mode=HTML, reply_markup=markup)
        except BadRequest as e:
            if not file_id:
                raise
            log.info("stored file id of %s rejected (%s), uploading again", scr.face, e)
            db.drop_file_id(scr.face)
            await present(bot, db.get_user(user_id), scr, new=new, cache=False)
            return
        _remember_file(scr, m)
        db.set_user(user_id, screen_msg=m.message_id, screen_kind="photo")
        return
    if msg_id and kind == "text" and not new:
        try:
            await bot.edit_message_text(scr.text, chat_id=user_id, message_id=msg_id, parse_mode=HTML,
                                        reply_markup=markup)
            return
        except BadRequest as e:
            if "not modified" in str(e):
                return
            log.info("edit_text failed, resending: %s", e)
    await remove(bot, user_id, msg_id)
    db.set_user(user_id, screen_msg=None, screen_kind=None)
    m = await bot.send_message(user_id, scr.text, parse_mode=HTML, reply_markup=markup)
    db.set_user(user_id, screen_msg=m.message_id, screen_kind="text")


async def refresh(bot, user_id: int, new: bool = False) -> None:
    """Draw the current screen from the DB. If Telegram fails on the way, draw it once more as a new message:
    the state is already saved, so nothing is lost and the user isn't left with dead buttons."""
    for attempt in range(2):
        user = db.get_user(user_id)
        scr = screen_for(user)
        try:
            await present(bot, db.get_user(user_id), scr, new=new or attempt > 0)
            return
        except RetryAfter as e:
            await asyncio.sleep(e.retry_after + 0.5)
        except Forbidden:
            return                              # the user has blocked the bot
        except NetworkError as e:
            if isinstance(e, BadRequest):
                raise
            log.warning("user %s: Telegram failed while showing the screen: %s", user_id, e)
            await asyncio.sleep(1.5)
    activity_log.event(f"⚠️ {user_id}: экран не показан из-за сбоя связи (покажется по /start или кнопке)")


async def clear_reminder(bot, user) -> None:
    if user["remind_msg"]:
        db.set_user(user["user_id"], remind_msg=None)
        await remove(bot, user["user_id"], user["remind_msg"])


# ---------- actions ----------

def act(user, kind: str, arg: str) -> str | None:
    """Apply a button press to the DB. Returns the pop-up text, if any; raises game.Stale for a dead button."""
    user_id = user["user_id"]
    if kind == "m":
        if arg in ("play", "review"):
            rnd = game.current_round(user)
            if rnd:                                      # an unfinished round comes first
                db.set_view(user_id, "round", rnd["id"])
            elif arg == "play":
                game.start_level(db.get_user(user_id))
                activity_log.event(f"▶️ {user_id}: начал уровень {game.level_of(user)}")
            elif game.start_review(db.get_user(user_id)) is None:
                db.bump_ui(user_id)
                return "Пока некого вспоминать"
            else:
                activity_log.event(f"🔁 {user_id}: вспоминает знакомых")
        elif arg in ("menu", "progress", "method"):
            db.set_view(user_id, arg)
        else:
            raise game.Stale
        return None
    if kind == "s" and arg in ("on", "off"):
        db.set_user(user_id, remind=int(arg == "on"))
        db.bump_ui(user_id)
        return None
    return game.press(user, kind, arg)


def log_finish(user_before) -> None:
    """Write the round's result to the journal once the round is over."""
    user = db.get_user(user_before["user_id"])
    if user_before["view"] != "round" or user["view"] != "result":
        return
    rnd = db.get_round(user["view_arg"], user["user_id"])
    res = json.loads(rnd["result"])
    what = f"уровень {res['level']}" if res["kind"] == "level" else "знакомые"
    stars = " " + "⭐" * res["stars"] if res.get("stars") else ""
    activity_log.event(f"🏁 {user['user_id']}: {what} — {round(res['share'] * 100)}%{stars} "
                       f"({len(res['marks'])} вопр.)")


# ---------- handlers ----------

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/start — the menu, or the unfinished round. /menu — leave the round and open the menu."""
    global running
    if reject(update):
        return
    msg = update.message
    tg_user = update.effective_user
    leave = (msg.text or "").startswith("/menu")
    running += 1
    try:
        async with lock_for(tg_user.id):
            user, is_new = db.touch_user(tg_user.id, tg_user.username, tg_user.first_name)
            if is_new:
                activity_log.event(f"👤 новый пользователь {tg_user.id} @{tg_user.username or '—'}")
            rnd = game.current_round(user)
            if rnd and leave:
                with db.tx():
                    game.abandon(user, rnd)
                activity_log.event(f"🚪 {tg_user.id}: вышел из раунда")
            elif rnd:
                db.set_view(tg_user.id, "round", rnd["id"])
            else:
                db.set_view(tg_user.id, "menu")
            await remove(context.bot, tg_user.id, msg.message_id)
            await clear_reminder(context.bot, user)
            await refresh(context.bot, tg_user.id, new=True)
    finally:
        running -= 1


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if reject(update) or update.effective_user.id != ADMIN_ID:
        return
    s = db.admin_stats(time.time() - 86400)
    levels = ", ".join(f"{r[0]}: {r[1]}" for r in s["levels"])
    await update.message.reply_text(
        f"👥 Пользователей: {s['users']} · за сутки: {s['active']}\n🏁 Раундов за сутки: {s['rounds']}\n"
        f"🙂 Знакомств: {s['people']}\n🏅 По уровням — {levels}")


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    global running
    q = update.callback_query
    if reject(update):
        return
    user_id = update.effective_user.id
    bot = context.bot
    kind, ui, arg = ((q.data or "").split(":", 2) + ["", ""])[:3]
    pressed = q.message.message_id if q.message else None
    running += 1
    try:
        async with lock_for(user_id):
            user, _ = db.touch_user(user_id, update.effective_user.username, update.effective_user.first_name)
            if kind == "rm":                       # buttons of a reminder
                await on_reminder_button(bot, user, q, ui, pressed)
                return
            on_screen = pressed is not None and pressed == user["screen_msg"]
            toast = None
            try:
                if not on_screen or not ui.isdigit() or int(ui) != user["ui"]:
                    raise game.Stale
                toast = act(user, kind, arg)
            except game.Stale:
                # a second tap, or a message from the past: the current screen is drawn again in its place
                await ack(q)
                if not on_screen:
                    await remove(bot, user_id, pressed)
                if on_screen or not user["screen_msg"]:
                    await refresh(bot, user_id)
                return
            await ack(q, toast)
            await clear_reminder(bot, user)
            await refresh(bot, user_id)
            log_finish(user)
    finally:
        running -= 1


async def on_reminder_button(bot, user, q, what: str, pressed: int | None) -> None:
    user_id = user["user_id"]
    if what == "off":
        db.set_user(user_id, remind=0, remind_msg=None)
        await ack(q, "🔕 Больше не напоминаю. Включить — в 📊 Прогресс")
        await remove(bot, user_id, pressed)
        activity_log.event(f"🔕 {user_id}: выключил напоминания")
        if user["view"] == "progress":
            await refresh(bot, user_id)
        return
    toast = None
    rnd = game.current_round(user)
    if rnd:
        db.set_view(user_id, "round", rnd["id"])
    elif game.start_review(db.get_user(user_id)) is None:
        db.set_view(user_id, "menu")
        toast = "Пока некого вспоминать"
    else:
        activity_log.event(f"🔁 {user_id}: вспоминает знакомых (по напоминанию)")
    db.set_user(user_id, remind_msg=None)
    await ack(q, toast)
    await remove(bot, user_id, pressed, user["remind_msg"])
    await refresh(bot, user_id, new=True)


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """A message: a typed name during the check, or the user's own association while meeting a person."""
    global running
    if reject(update):
        return
    msg = update.message
    user_id = update.effective_user.id
    bot = context.bot
    running += 1
    try:
        async with lock_for(user_id):
            user, _ = db.touch_user(user_id, update.effective_user.username, update.effective_user.first_name)
            used = game.typed(user, msg.text or "") if user["view"] == "round" else None
            await remove(bot, user_id, msg.message_id)            # the answer must not stay in the chat as a crib
            if used:
                await refresh(bot, user_id)
                log_finish(user)
            elif not user["screen_msg"]:
                await refresh(bot, user_id, new=True)
    finally:
        running -= 1


async def on_other(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Stickers, photos, voice: nothing to do with them; removed so that the game screen stays in view."""
    if reject(update):
        return
    db.touch_user(update.effective_user.id, update.effective_user.username, update.effective_user.first_name)
    await remove(context.bot, update.effective_user.id, update.message.message_id)


# ---------- reminders ----------

async def remind_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """About a day after the last visit: "people you met are waiting". At most one a day; after three in a row
    left unanswered the bot stops."""
    bot = context.bot
    now = time.time()
    for row in db.users_to_remind(now, REMIND_IDLE, REMIND_MAX_MISS):
        user_id = row["user_id"]
        async with lock_for(user_id):
            user = db.get_user(user_id)
            game.current_round(user)                     # closes a round abandoned long ago
            due = db.due_count(user_id, now)
            if not due:
                continue
            # written before the send: a lost reply from Telegram must not turn into a second reminder
            db.set_user(user_id, remind_at=now, remind_miss=user["remind_miss"] + 1, remind_msg=None)
            await remove(bot, user_id, user["remind_msg"])
            try:
                m = await bot.send_message(
                    user_id, "👋 Помнишь, как их зовут?",
                    reply_markup=kb([[(f"🔁 Знакомые · {due}", "rm:go"), ("🔕", "rm:off")]]))
            except Forbidden:
                db.set_user(user_id, remind=0)           # blocked the bot: stop writing
                continue
            except TelegramError as e:
                log.warning("reminder to %s failed: %s", user_id, e)
                db.set_user(user_id, remind_at=now - REMIND_IDLE + 3600, remind_miss=user["remind_miss"])
                continue
            db.set_user(user_id, remind_msg=m.message_id)
            activity_log.event(f"🔔 {user_id}: напоминание, знакомых {due}")
        await asyncio.sleep(0.1)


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
    activity_log.event(f"⚠️ ошибка: {type(err).__name__}: {str(err)[:200]}")
    if isinstance(update, Update) and is_allowed(update):
        try:
            await context.bot.send_message(update.effective_user.id, "⚠️ Что-то пошло не так. /start — продолжить")
        except TelegramError:
            pass
    if ADMIN_ID and time.monotonic() - last_error_notice >= 60:
        last_error_notice = time.monotonic()
        try:
            await context.bot.send_message(ADMIN_ID, f"⚠️ Бот имён и лиц: {type(err).__name__}: {str(err)[:500]}")
        except TelegramError:
            pass


# ---------- self-restart on code change ----------

def code_fingerprint() -> str:
    h = hashlib.sha256()
    for path in sorted(BOT_DIR.glob("*.py")) + [BOT_DIR / ".env"]:
        if path.exists():
            h.update(path.name.encode())
            h.update(path.read_bytes())
    return h.hexdigest()


STARTUP_FINGERPRINT = code_fingerprint()


async def import_error() -> str:
    """What breaks the new code on start (a name missing from another module, say), or "". Compiling doesn't
    see it, and a bot that can't start goes round in a crash loop."""
    check = await asyncio.create_subprocess_exec(sys.executable, "-c", "import bot", cwd=BOT_DIR,
                                                 stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    try:
        _, err = await asyncio.wait_for(check.communicate(), 60)
    except asyncio.TimeoutError:
        check.kill()
        return ""
    return err.decode(errors="replace").strip() if check.returncode else ""


async def maybe_restart(app: Application) -> None:
    """Exit (systemd starts us again) if the code changed and no handler is running. Rounds live in the DB,
    so a restart in the middle of one is invisible to the player."""
    global STARTUP_FINGERPRINT
    if running or code_fingerprint() == STARTUP_FINGERPRINT:
        return
    try:
        for path in BOT_DIR.glob("*.py"):
            py_compile.compile(str(path), doraise=True)
        error = await import_error()
    except py_compile.PyCompileError as e:
        error = e.msg
    if error:
        log.error("New code is broken, not restarting: %s", error)
        STARTUP_FINGERPRINT = code_fingerprint()
        if ADMIN_ID:
            try:
                await app.bot.send_message(ADMIN_ID, "⚠️ Код бота имён и лиц изменён, но содержит ошибку, "
                                                     "перезапуск отменён:\n" + error[-3000:])
            except TelegramError:
                pass
        return
    if running:
        return
    log.info("Code changed, restarting")
    os.kill(os.getpid(), 15)


async def periodic(context: ContextTypes.DEFAULT_TYPE) -> None:
    await maybe_restart(context.application)


async def on_startup(app: Application) -> None:
    activity_log.cleanup()
    try:
        await app.bot.set_my_commands([BotCommand("start", "Играть"), BotCommand("menu", "Выйти в меню")])
        await app.bot.set_my_short_description("Игра-тренажёр: учит запоминать имена и лица приёмами мнемонистов.")
        await app.bot.set_my_description(
            "🧠 Тренажёр памяти на имена и лица.\n\nПоказываю людей — ты запоминаешь, как их зовут, потом "
            "проверяю. 12 уровней: от трёх имён до дюжины людей с фамилиями и профессиями. По пути учу приёмам "
            "мнемонистов, а знакомые возвращаются через день, три, неделю.\n\n"
            "Лица нарисованы нейросетью: таких людей не существует.")
    except TelegramError as e:
        log.warning("commands/description: %s", e)
    log.info("Started; faces: %d", len(game.FACES))


def main() -> None:
    os.umask(0o077)          # the DB (with its -wal/-shm files) and logs are readable by the owner only
    if not TOKEN:
        sys.exit(f"Set TELEGRAM_BOT_TOKEN in {BOT_DIR / '.env'}")
    if len(game.FACES) < 50:
        sys.exit(f"No faces in {game.FACES_DIR}")
    db.conn()
    app = (Application.builder().token(TOKEN)
           .request(TgRequest(connection_pool_size=256))      # 256 — the pool PTB itself gives the bot
           .concurrent_updates(True).post_init(on_startup).build())
    only_messages = filters.UpdateType.MESSAGE
    app.add_handler(CommandHandler(["start", "menu"], cmd_start, filters=only_messages))
    app.add_handler(CommandHandler("stats", cmd_stats, filters=only_messages))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(only_messages & filters.TEXT & ~filters.COMMAND, on_text))
    app.add_handler(MessageHandler(only_messages & ~filters.TEXT & ~filters.COMMAND, on_other))
    app.add_error_handler(on_error)
    app.job_queue.run_repeating(periodic, interval=30, first=30)
    app.job_queue.run_repeating(remind_job, interval=300, first=60)
    log.info("Bot starting (%s)", "public" if PUBLIC else f"allowed: {sorted(ALLOWED_IDS)}")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
