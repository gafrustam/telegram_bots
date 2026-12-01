#!/usr/bin/env python3
"""Telegram bot that forwards messages to Claude Code and reports the result."""

import asyncio
import hashlib
import html
import json
import logging
import os
import py_compile
import re
import shutil
import signal
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from collections import Counter, deque
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import activity_log as journal
import tgformat

from telegram import (
    BotCommand, BotCommandScopeChat, Chat, InlineKeyboardButton, InlineKeyboardMarkup, Message, Update,
)
from telegram.constants import ChatAction
from telegram.error import BadRequest, NetworkError, RetryAfter, TelegramError, TimedOut
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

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
# Numeric Telegram user ID: unlike a username, it can't be changed or taken over by someone else.
ALLOWED_USER_ID = int(os.environ.get("ALLOWED_USER_ID", "0"))
CLAUDE_BIN = os.environ.get("CLAUDE_BIN", "claude")
CODEX_BIN = os.environ.get("CODEX_BIN", "codex")
AGY_BIN = os.environ.get("AGY_BIN", "agy")  # Google Antigravity CLI: the "agy" button runs tasks there
# The "agy" button keeps Gemini 3.8 Flash High. Since 28.11.2026 agy also has Gemini 4 Hydrogen: its effort is a part
# of the model id (`agy models`: low/medium/high/xhigh; `--effort max` is refused), so xhigh is its maximum.
AGY_MODEL = os.environ.get("AGY_MODEL", "gemini-3.8-flash-high")
WORKDIR = os.environ.get("CLAUDE_WORKDIR", str(BOT_DIR))
UPDATE_INTERVAL = 15  # seconds between status message edits
VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")
TG_LIMIT = 4000

SYSTEM_HINT = (
    f"You are being run by a Telegram bot whose code lives in {BOT_DIR}. "
    "If you change the bot's code, do NOT restart the coder-bot service yourself: "
    "the bot detects the change and restarts itself after you finish.\n\n"
    "The user sometimes sends secrets (API keys, tokens, passwords) to be stored on the server. "
    "Save a secret where it belongs (usually the project's .env, file mode 600) and never repeat it in your "
    "answer: refer to it only by name, e.g. 'OPENAI_API_KEY saved to /path/.env'. If the user's message "
    "contains a secret, end your answer with the line [[delete-user-message]] so the bot deletes that "
    "message from the chat."
)
SECRET_MARKER = "[[delete-user-message]]"

UPLOADS_DIR = BOT_DIR / "uploads"  # files sent to the bot; kept so later turns can refer to them
OUTBOX_DIR = BOT_DIR / "outbox"  # per-task folders; files Claude puts there are sent to the user
TG_SEND_LIMIT = 50 * 1024 * 1024  # max file size a bot can send
ALBUM_WAIT = 1.5  # seconds to collect all photos of an album
TRANSCRIBE_TIMEOUT = 15 * 60
CLAUDE_TIMEOUT = 3 * 3600  # a hung Claude run must not block the chat (and restarts) forever
VOICE_TO_CLAUDE = False  # False: only send the transcript back (test mode), True: also run it as a task
STOP_GRACE = 5  # seconds a stopped run gets to end by itself, before each harder signal
IDLE_GRACE = 30  # nothing is going on, yet the input is still open: this long, and the bot closes it
BTW_TIMEOUT = 5 * 60
BTW_EFFORT = "medium"  # a short side question: neither the wait nor the thinking of the main task
BTW_PROMPT = (
    "[Побочный вопрос пользователя. Основная задача, если она идёт, продолжается в другом процессе и не прервана, "
    "её свежие результаты тебе здесь не видны. Ответь коротко. Не продолжай основную задачу, не меняй файлы и "
    "ничего не запускай надолго. Этот ответ в основной разговор не попадёт.]\n\n{question}"
)

CLOCKS = "🕐🕑🕒🕓🕔🕕🕖🕗🕘🕙🕚🕛"

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("coder_bot")

shutting_down = False
running_tasks = 0
chat_locks: dict[tuple[int, str], asyncio.Lock] = {}  # serialize turns within each engine
chat_pending: dict[int, int] = {}  # tasks running or queued per chat
active_runs: dict[tuple[int, str], "Run"] = {}  # the task running in a chat
asking: dict[int, tuple[str, str]] = {}  # a button was pressed and the next message is for it: "btw" or "more"
btw_question: dict[int, object] = {}  # "💬 Какой вопрос?" sent while no task is running, to delete it later
btw_slot = asyncio.Semaphore(1)  # a second Claude next to the main task is the most this server should take
transcribe_slot = asyncio.Semaphore(1)  # Whisper needs ~600 MB: never two at once on this server

# Per-chat state, persisted across restarts:
# {"<chat_id>": {"mode": "new"|"continue", "session": str|None, "prompt_msg": int|None, "restart_msg": int|None}}
STATE_FILE = BOT_DIR / ".state.json"
try:
    state: dict[str, dict] = json.loads(STATE_FILE.read_text())
except (OSError, ValueError):
    state = {}


def save_state() -> None:
    # write-then-rename: a crash mid-write can't leave a truncated state file
    tmp = STATE_FILE.with_suffix(".tmp")
    with os.fdopen(os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600), "w") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(STATE_FILE)


def chat_state(chat_id: int) -> dict:
    st = state.setdefault(str(chat_id), {})
    st.setdefault("session", None)
    st.setdefault("prompt_msg", None)
    if st.get("mode") not in ("new", "continue"):  # tolerate old or broken state
        st["mode"] = "continue"
    return st


def code_fingerprint() -> str:
    h = hashlib.sha256()
    for path in sorted(BOT_DIR.glob("*.py")) + [BOT_DIR / ".env"]:
        if path.exists():
            h.update(path.name.encode())
            h.update(path.read_bytes())
    return h.hexdigest()


STARTUP_FINGERPRINT = code_fingerprint()


def fmt_duration(seconds: float) -> str:
    s = int(seconds)
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h} ч {m:02d} мин {s:02d} с"
    if m:
        return f"{m} мин {s:02d} с"
    return f"{s} с"


def chunks(text: str, size: int = TG_LIMIT) -> list[str]:
    parts = []
    while len(text) > size:
        cut = text.rfind("\n", 0, size)
        if cut < size // 2:
            cut = size
        parts.append(text[:cut])
        text = text[cut:].lstrip("\n")
    parts.append(text)
    return parts


# ---------- usage-limit handling ----------

LIMIT_RE = re.compile(r"(usage limit|limit reached|hit your [\w\- ]{0,20}limit|rate limit|out of (extra )?usage)", re.I)
EPOCH_RE = re.compile(r"\|(\d{10})\b")
RESET_RE = re.compile(
    r"resets?\s+(?:at\s+)?"
    r"(?P<date>[A-Z][a-z]{2,8}\s+\d{1,2},?\s+(?:at\s+)?)?"
    r"(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>am|pm)?"
    r"(?:\s*\((?P<tz>[^)]+)\))?",
    re.I,
)


def is_limit_error(text: str) -> bool:
    return bool(LIMIT_RE.search(text))


def parse_reset_time(text: str) -> datetime | None:
    m = EPOCH_RE.search(text)
    if m:
        return datetime.fromtimestamp(int(m.group(1)), tz=timezone.utc)

    m = RESET_RE.search(text)
    if not m:
        return None
    try:
        tz = ZoneInfo(m.group("tz").strip()) if m.group("tz") else datetime.now().astimezone().tzinfo
    except Exception:
        tz = datetime.now().astimezone().tzinfo
    hour = int(m.group("h"))
    minute = int(m.group("m") or 0)
    ap = (m.group("ap") or "").lower()
    if ap == "pm" and hour != 12:
        hour += 12
    elif ap == "am" and hour == 12:
        hour = 0
    if hour > 23 or minute > 59:
        return None

    now = datetime.now(tz)
    if m.group("date"):
        date_str = re.sub(r"[,\s]+(at\s+)?$", "", m.group("date").strip().replace(",", ""))
        for fmt in ("%b %d", "%B %d"):
            try:
                d = datetime.strptime(f"{date_str} {now.year}", f"{fmt} %Y")
                result = now.replace(month=d.month, day=d.day, hour=hour, minute=minute, second=0, microsecond=0)
                if result < now - timedelta(days=1):
                    result = result.replace(year=now.year + 1)
                return result
            except ValueError:
                continue
    result = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if result < now:
        result += timedelta(days=1)
    return result


LIMIT_KINDS = {"five_hour": "5-часовой лимит", "seven_day": "недельный лимит",
               "seven_day_opus": "недельный лимит Opus", "seven_day_sonnet": "недельный лимит Sonnet"}
# Longer than a 5-hour window can last: a weekly limit, say. An agent out of limits for that long can't be waited for:
# "Вместе" hands all the work over to the other agent, a task of one agent offers to. Shorter limits are waited out.
LONG_LIMIT = 5 * 3600 + 10 * 60


def limit_type(raw: str, info: dict | None) -> str:
    """five_hour, seven_day, seven_day_opus, …; "" when it can't be told."""
    kind = (info or {}).get("rateLimitType") or ""
    if kind:
        return kind
    for pattern, kind in ((r"5-hour|session", "five_hour"), (r"Opus limit", "seven_day_opus"),
                          (r"Sonnet limit", "seven_day_sonnet"), (r"week", "seven_day")):
        if re.search(pattern, raw, re.I):
            return kind
    return ""


def kind_label(kind: str) -> str:
    return LIMIT_KINDS.get(kind) or ("недельный лимит" if kind.startswith("seven_day") else "лимит")


def limit_kind(raw: str, info: dict | None) -> str:
    return kind_label(limit_type(raw, info))


def limit_is_long(reset: datetime | None, kind: str) -> bool:
    if reset is None:
        return kind.startswith("seven_day")
    return reset.timestamp() - time.time() > LONG_LIMIT


def limit_reset(raw: str, info: dict | None) -> datetime | None:
    """When the limit resets: from the stream's rate_limit_event if there was one, else from the text."""
    if info and info.get("resetsAt"):
        return datetime.fromtimestamp(int(info["resetsAt"]), tz=timezone.utc)
    if info and info.get("provider") == "Codex":
        return codex_retry_time(raw) or parse_reset_time(raw)
    return parse_reset_time(raw)


def fmt_vn(moment: datetime) -> str:
    return f"{moment.astimezone(VN_TZ):%d.%m %H:%M}"


def limit_message(raw: str, elapsed: float, info: dict | None, auto_resume: bool, provider: str = "Claude") -> str:
    reset = limit_reset(raw, info)
    lines = [f"⛔️ Не выполнено: у {provider} закончился {limit_kind(raw, info)}", ""]
    if reset:
        left = (reset - datetime.now(timezone.utc)).total_seconds()
        lines.append(f"🔄 Лимиты обновятся: {fmt_vn(reset)} (по Вьетнаму)")
        if left > 0:
            lines.append(f"⏳ Осталось: {fmt_duration(left)}")
    else:
        lines.append("🔄 Время сброса лимитов определить не удалось.")
    if auto_resume:
        lines.append("🔁 Когда лимиты обновятся, задача продолжится автоматически")
    lines.append(f"⏱ Время работы: {fmt_duration(elapsed)}")
    if not reset:  # the raw text gives the reset time in UTC: show it only when we couldn't parse it
        lines += ["", f"Ответ {provider}:\n{raw.strip()}"]
    return "\n".join(lines)


# What is known about each agent's limits, per chat: until when (epoch) and which limit. Claude's comes from its usage
# (checked every few minutes) and from rejected requests, Codex's from rejected requests (checked again at the reset).
LIMIT_STATE = {"claude": ("limit_until", "limit_kind"), "codex": ("codex_limit_until", "codex_limit_kind")}
PROVIDER_NAMES = {"claude": "Claude", "codex": "Codex"}


def provider_of(mkey: str) -> str | None:
    """Whose limits a model spends; agy and "Вместе" have none of their own."""
    if mkey in CODEX_MODELS:
        return "codex"
    return None if mkey in AGY_MODELS or mkey == DUO or mkey not in MODELS else "claude"


def known_limit(st: dict, provider: str) -> tuple[datetime, str] | None:
    until_key, kind_key = LIMIT_STATE[provider]
    until = st.get(until_key) or 0
    return (datetime.fromtimestamp(until, timezone.utc), st.get(kind_key) or "") if until > time.time() else None


def note_limit(st: dict, provider: str, reset: datetime | None, kind: str) -> None:
    """The agent is out of limits until `reset`: nothing is started for it before then; the latest reset wins.
    Sonnet's own weekly limit doesn't stop Opus, the one "Вместе" runs, so it isn't noted."""
    if not reset or kind == "seven_day_sonnet":
        return
    until_key, kind_key = LIMIT_STATE[provider]
    if reset.timestamp() > (st.get(until_key) or 0):
        st[until_key], st[kind_key] = reset.timestamp(), kind


def forget_limit(st: dict, provider: str) -> None:
    """The agent has just worked: whatever was noted about its limits is over."""
    until_key, kind_key = LIMIT_STATE[provider]
    if st.get(until_key):
        st[until_key] = st[kind_key] = None
        save_state()


def out_for_long(st: dict, provider: str) -> bool:
    known = known_limit(st, provider)
    return bool(known) and limit_is_long(*known)


def limits_line(st: dict) -> str:
    """For the prompt: who can't take tasks for long, so the owner picks the other one."""
    lines = []
    for provider in LIMIT_STATE:
        known = known_limit(st, provider)
        if known and limit_is_long(*known):
            lines.append(f"⛔️ {PROVIDER_NAMES[provider]}: {kind_label(known[1])} до {fmt_vn(known[0])}")
    return "\n".join(lines)


def transcript(provider: str, session: str | None) -> Path | None:
    """Where an agent keeps a conversation: the other one reads it when it takes the work over."""
    if not session or not re.fullmatch(r"[\w-]+", session):
        return None
    if provider == "claude":
        found = (Path.home() / ".claude" / "projects").glob(f"*/{session}.jsonl")
    else:
        found = (Path.home() / ".codex" / "sessions").glob(f"*/*/*/rollout-*-{session}.jsonl")
    return next(iter(found), None)


# ---------- a running task and its buttons ----------

class Run:
    """A task in progress: what the buttons and the user's next messages can do with it."""

    def __init__(self, chat_id: int, mkey: str, sources: list, slot: str | None = None) -> None:
        self.chat_id, self.mkey = chat_id, mkey
        self.slot = slot or session_key(mkey)  # where it runs: its engine, or the engine's second lane (see lane_slot)
        self.sources = sources         # messages to delete if a secret turns up; follow-ups join them
        self.follow_ups: list[str] = []
        self.proc: asyncio.subprocess.Process | None = None
        self.session: str | None = None
        self.checkpoint: dict | None = None
        self.accepting = False         # Claude's input is open: what the user writes goes straight to it
        self.untaken: deque = deque()  # written to Claude, not in the conversation yet: a message, None for the task itself
        self.stopped = False
        self.stopper: asyncio.Task | None = None
        self.panel: int | None = None  # the message with the buttons
        self.panel_lock = asyncio.Lock()
        self.over = False
        self.picking: str | None = None  # "👥 Ещё агент" was pressed here: "?" while choosing, then the chosen model

    def title(self) -> str:
        return brain_label(self.mkey) + lane_mark(self.slot)

    def who(self) -> str:
        return MODELS[self.mkey][0] + lane_mark(self.slot)

    def remember_session(self, session: str | None) -> None:
        if session and session != self.session:
            self.session = session
            if self.checkpoint is not None:
                self.checkpoint["session"] = session
                save_state()

    def write(self, text: str, message=None) -> None:
        self.untaken.append(message)
        event = {"type": "user", "message": {"role": "user", "content": text}, "parent_tool_use_id": None, "session_id": ""}
        self.proc.stdin.write(json.dumps(event, ensure_ascii=False).encode() + b"\n")

    def close_input(self) -> None:
        if self.accepting:
            self.accepting = False
            self.proc.stdin.close()


async def force_stop(proc: asyncio.subprocess.Process, grace: float) -> None:
    for sig, pause in ((signal.SIGTERM, grace), (signal.SIGKILL, STOP_GRACE)):
        try:
            await asyncio.wait_for(proc.wait(), pause)
            return
        except asyncio.TimeoutError:
            try:
                os.killpg(proc.pid, sig)
            except ProcessLookupError:
                return


def request_stop(run: Run) -> None:
    """Claude interrupts itself at once and keeps the session intact, background tasks included; a signal is
    for a process that doesn't react, and for agy, which has no other way."""
    run.stopped = True
    if run.checkpoint is not None:
        chat_state(run.chat_id).get("active_by_engine", {}).pop(run.slot, None)
        run.checkpoint = None
        save_state()
    if run.proc is None:               # run_claude and run_agy look at the flag as soon as the process is there
        return
    grace = 0.0
    if run.accepting:
        grace = STOP_GRACE
        request = {"type": "control_request", "request_id": uuid.uuid4().hex, "request": {"subtype": "interrupt"}}
        run.proc.stdin.write(json.dumps(request).encode() + b"\n")
        run.close_input()
    run.stopper = asyncio.create_task(force_stop(run.proc, grace))


PANEL_ASKS = {"btw": "💬 Какой вопрос?", "more": "➕ Что добавить?"}


def asked(chat_id: int) -> tuple[str | None, str | None, str | None]:
    """What the next message is for: (action, target, model). "btw"/"more" target a task by its slot, "new" names the
    model chosen in «👥 Ещё агент»."""
    return asking.get(chat_id, (None, None, None))


def engine_busy(chat_id: int, engine: str) -> bool:
    lock = chat_locks.get((chat_id, engine))
    return (chat_id, engine) in active_runs or bool(lock and lock.locked())


# A second task of a busy engine runs next to the first, in the engine's second lane (asked for 26.11.2026: «на нового
# агента нельзя выбрать, какой он будет»). It starts as a fork of the engine's conversation (Claude and Codex both can):
# it knows everything said so far, and the conversation of the first task goes on as it was. That conversation learns
# what the second task did from a note (lane_notes). Two agents of one kind at once are as much as this server's
# memory takes.
LANE_ENGINES = ("session", "codex_session")
LANE = "#2"
PROVIDER_CAP = 2
LANE_FORK = ("[Это отдельная задача, параллельная основной. Если предыдущая задача этого разговора не закончена, её "
             "сейчас делает другой агент: не продолжай её и не мешай ей (её файлов и процессов без нужды не трогай). "
             "Сделай только то, что ниже.]\n\n")
LANE_NOTES = ("[Пока шла эта переписка, параллельно другие агенты выполнили задачи пользователя (для контекста, "
              "сами по себе ничего не требуют):\n\n{notes}]\n\n")
LANE_NOTE_SIZE = 1500
# The conversation of each second lane's last task: «➕ Вдогонку» to a task that takes no more input (Codex never
# does) waits for it and goes on there.
lane_sessions: dict[tuple[int, str], str] = {}


def lane_slot(engine: str) -> str:
    return engine + LANE


def is_lane(slot: str) -> bool:
    return slot.endswith(LANE)


def lane_mark(slot: str) -> str:
    """How the second lane signs: two tasks of one model may be at work at once."""
    return " ②" if is_lane(slot) else ""


def providers(mkey: str) -> set[str]:
    return {"claude", "codex"} if mkey == DUO else {provider_of(mkey) or ("agy" if mkey in AGY_MODELS else mkey)}


def provider_load(chat_id: int, provider: str) -> int:
    return sum(1 for (chat, _), run in active_runs.items() if chat == chat_id and provider in providers(run.mkey))


def free_slot(chat_id: int, mkey: str) -> str | None:
    """Where «👥 Ещё агент» can start a task of this model right now: its engine, or else the engine's second lane."""
    if not model_available(mkey) or any(provider_load(chat_id, p) >= PROVIDER_CAP for p in providers(mkey)):
        return None
    engine = session_key(mkey)
    if not engine_busy(chat_id, engine):
        return engine
    if engine in LANE_ENGINES and not engine_busy(chat_id, lane_slot(engine)):
        return lane_slot(engine)
    return None


def note_lane(st: dict, engine: str, who: str, prompt: str, answer: str) -> None:
    """What a second lane's task did, for the next turn of the engine's own conversation."""
    def cut(text: str) -> str:
        text = text.strip()
        return text if len(text) <= LANE_NOTE_SIZE else text[:LANE_NOTE_SIZE] + "…"
    notes = st.setdefault("lane_notes", {}).setdefault(engine, [])
    notes.append(f"{who}. Задача: {cut(prompt)}\nЕго ответ: {cut(answer) or '(пусто)'}")
    del notes[:-3]
    save_state()


def take_lane_notes(st: dict, engine: str) -> str:
    notes = (st.get("lane_notes") or {}).pop(engine, None)
    if not notes:
        return ""
    save_state()
    return LANE_NOTES.format(notes="\n\n".join(notes))


def free_agents(chat_id: int) -> list[list[str]]:
    """The models that can take a task right now, next to the ones running."""
    rows = ([k for k in keys if free_slot(chat_id, k)] for keys in MODEL_ROWS)
    return [row for row in rows if row]


def picked(run: Run) -> bool:
    """A model was chosen on this panel and the next message is its task."""
    return bool(run.picking and run.picking != "?" and asked(run.chat_id)[:2] == ("new", run.picking))


def panel_view(run: Run) -> tuple[str, InlineKeyboardMarkup | None]:
    if run.stopped:
        return "⏹ Останавливаю…", None
    back = [InlineKeyboardButton("⬅️ Назад", callback_data="run:back")]
    if run.picking == "?":
        rows = [[InlineKeyboardButton(button_label(k), callback_data=f"run:pick:{k}") for k in row]
                for row in free_agents(run.chat_id)]
        return "👥 Кому?", InlineKeyboardMarkup(rows + [back])
    if picked(run):
        return f"✍️ Что поручить {MODELS[run.picking][0]}?", InlineKeyboardMarkup([back])
    action, target, _ = asked(run.chat_id)
    question = PANEL_ASKS.get(action) if target == run.slot else None
    if question:
        return question, InlineKeyboardMarkup([back])
    return run.title(), InlineKeyboardMarkup([
        [InlineKeyboardButton("⏹ Остановить", callback_data="run:stop")],
        [InlineKeyboardButton("💬 /btw", callback_data="run:btw"), InlineKeyboardButton("➕ Вдогонку", callback_data="run:more")],
        [InlineKeyboardButton("👥 Ещё агент", callback_data="run:agents")],
    ])


async def show_panel(bot, run: Run) -> None:
    """The buttons of the task, at the very bottom of the chat, where the thumb is."""
    async with run.panel_lock:
        if run.over:
            return
        old, run.panel = run.panel, None
        if old:
            try:
                await bot.delete_message(run.chat_id, old)
            except TelegramError:
                pass
        text, markup = panel_view(run)
        for attempt in range(3):       # without the panel there is no way to stop the task
            try:
                run.panel = (await bot.send_message(run.chat_id, text, reply_markup=markup, disable_notification=True)).message_id
                return
            except TelegramError as e:
                log.warning("Could not show the task buttons: %s", e)
                await asyncio.sleep(2)


async def edit_panel(bot, run: Run) -> None:
    async with run.panel_lock:
        if run.panel:
            text, markup = panel_view(run)
            try:
                await bot.edit_message_text(text, run.chat_id, run.panel, reply_markup=markup)
            except TelegramError as e:
                log.info("Task buttons not updated: %s", e)


async def hide_panel(bot, run: Run) -> None:
    async with run.panel_lock:
        run.over = True
        if run.panel:
            try:
                await bot.delete_message(run.chat_id, run.panel)
            except TelegramError:
                pass


async def react(message, emoji: str) -> None:
    try:
        await message.set_reaction(emoji)
    except TelegramError as e:
        log.info("No reaction: %s", e)


async def send_parts(message, parts: list[str], markup=None, parse_mode=None) -> None:
    """A lost answer is worse than a rare duplicate, so a failed send is repeated."""
    for i, part in enumerate(parts):
        for attempt in (1, 2, 3):
            try:
                await message.reply_text(part, reply_markup=markup if i == len(parts) - 1 else None, parse_mode=parse_mode)
                break
            except BadRequest:
                raise
            except (NetworkError, RetryAfter) as e:
                if attempt == 3:
                    raise
                log.warning("Reply failed (%s), retry %d", e, attempt)
                await asyncio.sleep(getattr(e, "retry_after", 0) or 3 * attempt)


async def reply_parts(message, text: str, markup=None) -> None:
    """Long answers in parts. The agents write Markdown: it is shown as Telegram's formatting (tgformat), and a part
    Telegram refuses goes as the plain text it was before."""
    parts = tgformat.to_parts(text)
    for i, (formatted, plain) in enumerate(parts):
        buttons = markup if i == len(parts) - 1 else None
        try:
            await send_parts(message, [formatted], buttons, parse_mode="HTML")
        except BadRequest as e:
            log.warning("Formatted text refused (%s), sending it plain", e)
            await send_parts(message, chunks(plain), buttons)


async def reply_folded(message, head: str, body: str) -> None:
    """The header in sight, the text folded under it: a step of the work, the result comes later."""
    head_html = html.escape(head, quote=False)
    parts = tgformat.to_parts(body.strip() or "(пусто)", TG_LIMIT - len(head) - 10, quoted=True)
    for i, (formatted, plain) in enumerate(parts):
        top = head_html + "\n" if i == 0 else ""
        try:
            await send_parts(message, [f"{top}<blockquote expandable>{formatted}</blockquote>"], parse_mode="HTML")
        except BadRequest as e:        # the markup was refused: the same text without it, still folded
            log.warning("Folded text refused (%s), sending it plain", e)
            try:
                await send_parts(message, [f"{top}<blockquote expandable>{html.escape(plain, quote=False)}</blockquote>"],
                                 parse_mode="HTML")
            except BadRequest:
                await send_parts(message, chunks((head + "\n\n" if i == 0 else "") + plain))


# ---------- running Claude ----------

FILE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}


def note_tool(trace: dict, name: str, args: dict) -> None:
    if name == "Bash":
        trace["commands"].append(str(args.get("command", "")))
    elif name in FILE_TOOLS:
        trace["edits"].append((str(args.get("file_path") or args.get("notebook_path") or "?"), name))
    else:
        trace["tools"][name] += 1


async def run_claude(
    run: Run, prompt: str, resume: str | None, model: str, effort: str, outbox: Path, on_turn,
    fork: bool = False, timeout: float = CLAUDE_TIMEOUT, branch: bool = False,
) -> tuple[bool, str, str | None, dict]:
    """Return (success, text, session_id, trace) of the last answer; trace lists the commands and file edits
    Claude made and, under "limit", the rate_limit_info of a rejected request (usage limit hit).

    The input stays open while the task runs, so that the user's follow-ups get into the conversation. Claude
    reports each message it takes, which tells when nothing is left to do; then the input is closed and Claude
    exits. An answer given while more is coming goes to `on_turn(ok, text)`.
    `fork`: a side question that reads the session and leaves it as it is.
    `branch`: a conversation of its own that starts as a copy of `resume` (a task of the second lane)."""
    args = [
        CLAUDE_BIN, "-p",
        "--model", model,
        "--effort", effort,
        "--dangerously-skip-permissions",
        "--input-format", "stream-json", "--output-format", "stream-json", "--verbose", "--replay-user-messages",
        "--append-system-prompt",
        f"{SYSTEM_HINT}\n\nTo send files to the user in Telegram, save or copy them into {outbox} "
        "(create it if needed): the bot sends every file from there after you finish. "
        "Only put there files the user should receive.",
    ]
    if resume:
        args += ["--resume", resume]
    if fork:
        args += ["--no-session-persistence"] + (["--fork-session"] if resume else [])
    elif branch and resume:
        args += ["--fork-session"]
    proc = await asyncio.create_subprocess_exec(
        *args,
        cwd=WORKDIR,
        start_new_session=True,  # own process group: on timeout we kill Claude together with its children
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        limit=64 * 1024 * 1024,  # one event per line; tool results can be large
    )
    run.proc, run.accepting = proc, True
    trace: dict = {"commands": [], "edits": [], "tools": Counter(), "limit": None}
    result: dict | None = None         # the answer that looks like the last one
    delivered = False
    session: str | None = None
    stray: list[str] = []  # non-JSON output, shown if something goes wrong
    background = 0         # tasks Claude left running: it comes back when they finish
    thinking = True
    last_event = time.monotonic()

    def outcome(event: dict) -> tuple[bool, str]:
        text = str(event.get("result") or "").strip()
        if event.get("is_error") or event.get("subtype", "success") != "success":
            return False, text or f"subtype={event.get('subtype')}"
        return True, text or "(пустой ответ)"

    async def deliver(event: dict) -> None:
        nonlocal delivered
        delivered = True
        try:
            await on_turn(*outcome(event))
        except Exception:              # the answer is lost, the task must not be
            log.exception("Could not deliver an answer")

    async def read_events() -> None:
        nonlocal result, session, background, thinking, last_event
        async for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except ValueError:
                stray.append(line.decode(errors="replace"))
                continue
            last_event = time.monotonic()
            session = event.get("session_id") or session
            run.remember_session(session)
            kind = event.get("type")
            if kind == "assistant":
                for block in event.get("message", {}).get("content") or []:
                    if block.get("type") == "tool_use":
                        note_tool(trace, block.get("name", "?"), block.get("input") or {})
            elif kind == "rate_limit_event":
                info = event.get("rate_limit_info") or {}
                if info.get("status") == "rejected":
                    trace["limit"] = info
            elif kind == "system":
                if event.get("subtype") == "init":     # Claude starts a turn
                    thinking = True
                elif event.get("subtype") == "background_tasks_changed":
                    background = len(event.get("tasks") or [])
            elif kind == "user" and event.get("isReplay"):
                taken = run.untaken.popleft() if run.untaken else None
                if taken:
                    await react(taken, "👌")
            elif kind == "result":
                thinking = False
                if run.stopped:                        # Claude would go on to the follow-ups it hasn't taken yet
                    result = event
                    try:
                        os.killpg(proc.pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                    continue
                if result is not None:                 # it turned out not to be the last one
                    await deliver(result)
                    result = None
                if run.accepting and (run.untaken or background):
                    await deliver(event)
                else:
                    result = event
                    run.close_input()

    async def watch_idle() -> None:
        """A safety net: an input left open with nothing going on would hold the task for hours."""
        while run.accepting:
            await asyncio.sleep(min(5, IDLE_GRACE))
            if not thinking and not background and time.monotonic() - last_event > IDLE_GRACE:
                log.warning("Claude is idle with the input open, closing it")
                run.close_input()

    async def communicate() -> bytes:
        if run.accepting:
            run.write(prompt)
            await proc.stdin.drain()
        watcher = asyncio.create_task(watch_idle())
        try:
            err, _ = await asyncio.gather(proc.stderr.read(), read_events())
            await proc.wait()
        finally:
            watcher.cancel()
            run.accepting = False
        return err

    if run.stopped:                    # pressed before the process was there: it gets nothing to do
        run.close_input()
    try:
        err = await asyncio.wait_for(communicate(), timeout)
    except asyncio.TimeoutError:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await proc.wait()
        return False, f"Claude Code не уложился в {fmt_duration(timeout)} и был остановлен", session, trace
    err_s = err.decode(errors="replace").strip()

    ok, text = outcome(result) if result else (False, "")
    if run.stopped and not ok:         # a stop pressed too late doesn't take a finished answer away
        return False, "", session, trace
    if result is None:
        if delivered and proc.returncode == 0:         # everything has been said already
            return True, "", session, trace
        text = "\n".join(x for x in ("\n".join(stray), err_s) if x) or f"Claude Code завершился с кодом {proc.returncode}"
        return False, text, session, trace
    if not ok or (proc.returncode != 0 and not run.stopped):
        details = (text if not text.startswith("subtype=") else "") or err_s or f"subtype={result.get('subtype')}, код {proc.returncode}"
        return False, details, session, trace
    return True, text, session, trace


AGY_EDIT_TOOLS = {"edit_file", "write_file", "write_to_file", "replace_file_content", "multi_replace_file_content", "sed_file", "notebook_edit"}


async def run_agy(
    run: Run, prompt: str, resume: str | None, outbox: Path, timeout: float = CLAUDE_TIMEOUT,
) -> tuple[bool, str, str | None, dict]:
    """Same contract as run_claude, but the task runs in Antigravity (agy). agy has no
    --append-system-prompt, so the bot's hint goes in front of the prompt, and takes no follow-ups."""
    full_prompt = (
        f"[Instructions from the bot, not from the user]\n{SYSTEM_HINT}\n\n"
        f"To send files to the user in Telegram, save or copy them into {outbox} (create it if needed): "
        "the bot sends every file from there after you finish. Only put there files the user should receive.\n"
        "[End of bot instructions]\n\n"
        f"{prompt}"
    )
    # agy reads the prompt only from its argument; "--print=" keeps a prompt starting with "-" from looking like a flag
    model = AGY_MODELS.get(run.mkey, AGY_MODELS[AGY])[1]
    args = [AGY_BIN, "--output-format", "stream-json", "--dangerously-skip-permissions", "--model", model]
    if resume:
        args += ["--conversation", resume]
    args.append(f"--print={full_prompt}")
    proc = await asyncio.create_subprocess_exec(
        *args,
        cwd=WORKDIR,
        start_new_session=True,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        limit=64 * 1024 * 1024,
    )
    run.proc = proc
    if run.stopped:
        request_stop(run)
    trace: dict = {"commands": [], "edits": [], "tools": Counter(), "limit": None}
    result: dict | None = None
    session: str | None = None
    stray: list[str] = []

    async def read_events() -> None:
        nonlocal result, session
        async for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except ValueError:
                stray.append(line.decode(errors="replace"))
                continue
            session = event.get("conversation_id") or session
            kind = event.get("event")
            if kind == "step_update":
                step = event.get("step_update") or {}
                session = step.get("conversation_id") or session
                if step.get("step_type") == "tool" and step.get("state") == "DONE":  # each tool also has an ACTIVE event
                    info = step.get("tool_info") or {}
                    name, params = info.get("name") or step.get("tool_name") or "?", info.get("parameters") or {}
                    if name == "run_command":
                        trace["commands"].append(str(params.get("CommandLine", "")))
                    elif name in AGY_EDIT_TOOLS:
                        trace["edits"].append((str(params.get("Path") or params.get("TargetFile") or "?"), name))
                    else:
                        trace["tools"][name] += 1
            elif kind == "result":
                result = event.get("result") or {}
                session = result.get("conversation_id") or session
            run.remember_session(session)

    async def communicate() -> bytes:
        err, _ = await asyncio.gather(proc.stderr.read(), read_events())
        await proc.wait()
        return err

    try:
        err = await asyncio.wait_for(communicate(), timeout)
    except asyncio.TimeoutError:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await proc.wait()
        return False, f"agy не уложился в {fmt_duration(timeout)} и был остановлен", session, trace
    err_s = err.decode(errors="replace").strip()

    if result is None:
        text = "\n".join(x for x in ("\n".join(stray), err_s) if x) or f"agy завершился с кодом {proc.returncode}"
        return False, text, session or None, trace
    text = str(result.get("response") or "").strip()
    if result.get("status") != "SUCCESS" or proc.returncode != 0:
        details = str(result.get("error") or "").strip() or text or err_s or f"status={result.get('status')}, код {proc.returncode}"
        return False, details, session or None, trace
    return True, text or "(пустой ответ)", session or None, trace


CODEX_LIMIT_RE = re.compile(
    r"usage[_ ]limit|usageLimitExceeded|usageLimitReached|rate[_ -]?limit(?:ed| exceeded| reached|_exceeded)?"
    r"|too many requests|out of (?:usage|credits)|exhausted.*quota", re.I,
)


def codex_retry_time(text: str) -> datetime | None:
    # The CLI prints retry times in local time when the server supplied a resets_at value.
    match = re.search(r"try again (?:in|after) (\d+) (second|minute|hour)s?", text, re.I)
    if match:
        delay = timedelta(**{match[2].lower() + "s": int(match[1])})
        return datetime.now(timezone.utc) + delay
    match = re.search(r"try again (?:at|on) (.+?)(?:\.|\n|$)", text, re.I)
    if match:
        value = match[1].strip().replace(",", "").replace(" at ", " ")
        for fmt in ("%b %d %Y %I:%M %p", "%B %d %Y %I:%M %p", "%Y-%m-%d %H:%M"):
            try:
                return datetime.strptime(value, fmt).astimezone()
            except ValueError:
                pass
        if re.fullmatch(r"\d{1,2}:\d{2}(?:\s*[ap]m)?", value, re.I):
            return parse_reset_time("resets at " + value)
    return None


async def codex_limit_info(model: str) -> dict:
    """Read the current account windows from the installed Codex CLI after a rejected turn."""
    info = {"provider": "Codex"}
    proc = await asyncio.create_subprocess_exec(
        CODEX_BIN, "app-server", "--listen", "stdio://", cwd=WORKDIR,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )

    async def request(number, method, params):
        proc.stdin.write(json.dumps({"id": number, "method": method, "params": params}).encode() + b"\n")
        await proc.stdin.drain()
        async for line in proc.stdout:
            event = json.loads(line)
            if event.get("id") == number:
                return event.get("result") or {}
        return {}

    try:
        async with asyncio.timeout(12):
            await request(1, "initialize", {"clientInfo": {"name": "coder_bot", "version": "1"}})
            data = await request(2, "account/rateLimits/read", {})
        info["checked"] = bool(data)
        pools = [data.get("rateLimits") or {}]
        pools.extend(pool for pool in (data.get("rateLimitsByLimitId") or {}).values()
                     if pool.get("normalModelSlug") == model or pool.get("limitId") in (model, "codex"))
        for pool in pools:
            for key in ("primary", "secondary"):
                window = pool.get(key) or {}
                reset = window.get("resetsAt") or 0
                if window.get("usedPercent", 0) >= 100 and reset > max(time.time(), info.get("resetsAt", 0)):
                    duration = window.get("windowDurationMins")
                    info.update(resetsAt=reset, rateLimitType={300: "five_hour", 10080: "seven_day"}.get(duration))
    except (TimeoutError, OSError, ValueError, TypeError) as exc:
        log.warning("Codex quota lookup failed: %s", type(exc).__name__)
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        await proc.wait()
    return info


async def run_codex(run: Run, prompt: str, resume: str | None, outbox: Path,
                    side: bool = False, timeout: float = CLAUDE_TIMEOUT, mkey: str | None = None, branch: bool = False):
    """`side`: a side question in a fork of `resume`; `branch`: a task in a fork of it (a task of the second lane)."""
    _, model, effort = CODEX_MODELS[mkey or run.mkey]
    args = [CODEX_BIN, "exec", "--json", "--skip-git-repo-check", "-m", model,
            "-s", "read-only" if side else "workspace-write",
            "-c", f'model_reasoning_effort="{effort}"']
    if side and not resume:
        args.append("--ephemeral")
    if resume:
        args.extend(["fork" if side or branch else "resume", resume])
    args.append("-")
    task = f"{SYSTEM_HINT}\nSave files for Telegram in {outbox} if needed.\n\n{prompt}"
    proc = await asyncio.create_subprocess_exec(
        *args, cwd=WORKDIR, start_new_session=True, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, limit=64 * 1024 * 1024)
    run.proc = proc
    trace = {"commands": [], "edits": [], "tools": Counter(), "limit": None}
    answer = error = ""
    complete = False
    quota_failure = False

    async def read_events():
        nonlocal answer, error, complete, quota_failure
        async for line in proc.stdout:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            kind = event.get("type")
            if kind == "thread.started":
                run.remember_session(event["thread_id"])
            elif kind == "item.completed":
                item = event.get("item", {})
                typ = item.get("type")
                if typ == "agent_message":
                    answer = item.get("text", "")
                elif typ == "command_execution":
                    trace["commands"].append(item.get("command", ""))
                elif typ == "file_change":
                    trace["edits"].extend((c["path"], c.get("kind", "edit")) for c in item.get("changes", []))
            elif kind == "turn.completed":
                complete = True
            elif kind in ("error", "turn.failed"):
                detail = event.get("error")
                error = event.get("message") or (detail.get("message", "") if isinstance(detail, dict) else str(detail or ""))
                quota_failure = bool(CODEX_LIMIT_RE.search(json.dumps(event)))

    async def communicate():
        try:
            proc.stdin.write(task.encode())
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            proc.stdin.close()
        _, stderr = await asyncio.gather(read_events(), proc.stderr.read())
        await proc.wait()
        return stderr

    if run.stopped:
        request_stop(run)
    try:
        stderr = await asyncio.wait_for(communicate(), timeout)
    except asyncio.TimeoutError:
        return False, f"Codex превысил время {fmt_duration(timeout)}", run.session, trace
    finally:
        if proc.returncode is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await proc.wait()
    ok = proc.returncode == 0 and complete
    text = (answer or "(пустой ответ)") if ok else (error or stderr.decode(errors="replace")[-2000:] or f"Код {proc.returncode}")
    if not ok and not run.stopped and (quota_failure or CODEX_LIMIT_RE.search(text)):
        trace["limit"] = {"provider": "Codex"}
        try:
            trace["limit"] = await codex_limit_info(model)
        except OSError as exc:
            log.warning("Cannot start Codex quota lookup: %s", type(exc).__name__)
    return ok, text, run.session, trace


# ---------- "Вместе": two agents on one task ----------

DUO_ROLES = (
    "[Режим «вместе». Над задачей работают двое: {lead} ({lead_vendor}) делает её, пишет код и отвечает за итог; "
    "{helper} ({helper_vendor}) — второе мнение и ревьюер: проверяет, подсказывает, даёт обратную связь и берёт на себя "
    "то, с чем точно справится (поиск, проверки). Цель — результат лучше, чем у одного {lead}, даже ценой времени. "
    "Пользователь видит сообщения обоих; пишите по-русски.]"
)
DUO_ALONE = (
    "[Режим «вместе»: обычно задачу делает {usual} ({usual_vendor}), а ты, {you} ({you_vendor}), проверяешь. Сейчас "
    "{usual} недоступен ({why}), поэтому задачу целиком делаешь ты: и код, и итог за тобой. Пользователь видит твои "
    "сообщения; пиши по-русски.]"
)
DUO_DRAFT = (
    "{roles}\n\n"
    "Твой ход: сделай задачу как обычно. Необратимые и внешние действия (публикация, отправка сообщений, push, "
    "удаление данных, платежи) отложи до итогового шага — после проверки.{help}{no_net} Отчёт в конце — коротко и "
    "только о сделанном: что изменил (файлы, команды), что проверил, что отложил. Если что-то отложил, последней "
    "строкой поставь {pending}.\n\n"
    "Задача пользователя:\n{task}"
)
DUO_HELP = (
    " Если часть работы (поиск по коду, проверку, разбор логов) эффективнее отдать {helper}, можешь поручить её сам: "
    "`{codex} exec -m {helper_model} -s read-only --skip-git-repo-check -o /tmp/<файл> '<задание>'` — ответ будет в "
    "этом файле (у {helper} нет сети и прав на запись)."
)
DUO_NO_NET = (
    " У тебя нет сети: то, что требует интернета (push, публикации, запросы к API), не делай, а в ответе перечисли "
    "как оставшееся."
)
DUO_PREP_NOTES = (
    "\n\nПока ты был недоступен, {helper} подготовил заметки — это второе мнение, проверяй сам:\n{prep}"
)
DUO_PREP = (
    "{roles}\n\n"
    "{lead} сейчас недоступен ({why}), задача ждёт его: код и итог за ним. Пока есть время, подготовь для него "
    "заметки: разберись в задаче, найди нужные файлы и места в коде, предложи подход, перечисли риски и что "
    "проверить. Файлы задачи не меняй (временные — только в /tmp), внешних действий не делай. Коротко, по делу.\n\n"
    "Задача пользователя:\n{task}"
)
DUO_REVIEW = (
    "{roles}\n\n"
    "Твой ход: проверка и помощь. {lead} сделал свою часть, отчёт ниже. Код пишет он: файлы задачи не меняй, "
    "временные — только в /tmp. Проверь работу как строгий ревьюер: открой изменённые файлы, проверь факты и логику, "
    "запусти тесты и проверки, если это поможет. Каждую находку опиши так, чтобы её можно было сразу применить: файл, "
    "место, что не так, готовая правка. Внешних и необратимых действий не делай. Чего не смог проверить (например, "
    "без сети), так и напиши.\n"
    "Ответ коротко, самое важное сначала. Последняя строка — одна метка: {lgtm}, если замечаний нет, иначе {changes}.\n\n"
    "Задача пользователя:\n{task}\n\n"
    "Что {lead} менял и запускал (по журналу инструментов; правки через команды видны только в командах):\n{files}\n\n"
    "Отчёт {lead}:\n{draft}"
)
DUO_FINAL = (
    "Ниже ревью {helper} на твою работу. Проверь каждое замечание сам, не на слово: верное исправь, неверное отклони. "
    "Выполни отложенные действия, если они всё ещё нужны.{no_net} Затем дай пользователю итоговый ответ — "
    "самодостаточный и короткий; одной строкой — что изменилось после ревью и что ты отклонил.\n\n"
    "{touched}Ревью {helper}:\n{review}"
)
DUO_TOUCHED = "Что {helper} менял за время ревью (не должен был; проверь, не задело ли что-то):\n{files}\n\n"
DUO_SELF_REVIEW = (
    "Ревью не будет ({helper}: {why}). Проверь свою работу как строгий ревьюер, свежим взглядом: если менялся код, "
    "поручи проверку субагенту с чистым контекстом, если умеешь их запускать (дай ему задачу пользователя и список "
    "изменений, попроси искать ошибки), иначе перечитай сам. Исправь найденное, выполни отложенные действия, если они "
    "нужны, и дай пользователю итоговый ответ — самодостаточный и короткий.{no_net}"
)
DUO_TAKEOVER = (
    "[Режим «вместе».] Задачу делал {lead}, теперь он недоступен ({why}): итог за тобой. {review_note}Проверь текущее "
    "состояние файлов, доделай задачу, выполни отложенные действия, если они нужны, и дай пользователю итоговый ответ — "
    "самодостаточный и короткий; пиши по-русски.{no_net}\n\n"
    "Задача пользователя:\n{task}\n\n"
    "Что {lead} менял и запускал (по журналу инструментов; правки через команды видны только в командах):\n{files}\n\n"
    "Отчёт {lead}:\n{draft}{log}"
)
DUO_TAKEOVER_REVIEWED = (
    "Своё ревью его работы ты уже написал (оно выше в этом разговоре); теперь файлы задачи менять можно — исправь "
    "найденное сам. "
)
DUO_TAKEOVER_UNREVIEWED = "Ревью не было: сначала проверь его работу как строгий ревьюер. "
DUO_TAKEOVER_MORE = (
    "[Режим «вместе».] Задачу ниже вёл {lead}, сейчас он недоступен ({why}), поэтому отвечаешь ты.{no_net}\n\n"
    "Задача пользователя:\n{task}\n\nИтог {lead}:\n{final}"
)
DUO_LOG = "\n\nЕсли понадобится ход работы {lead} — его разговор в файле {path} (JSONL, читай с конца)."
DUO_MORE = "Пока шёл предыдущий шаг, пользователь дописал:\n{text}"
DUO_RESUMED = "[Этот шаг прерывался (перезапуск бота или лимит). Проверь, что уже сделано, и продолжай, не переделывая готовое.]\n\n"
DUO_PENDING, DUO_LGTM, DUO_CHANGES = "[[PENDING-ACTIONS]]", "[[LGTM]]", "[[CHANGES]]"
DUO_VENDORS = {"claude": "Anthropic", "codex": "OpenAI"}


def strip_duo_marks(text: str) -> str:
    for mark in (DUO_PENDING, DUO_LGTM, DUO_CHANGES):
        text = text.replace(mark, "")
    return text.strip()


def ends_with(text: str | None, mark: str) -> bool:
    """The agents put their verdict on the last line; the same words anywhere else don't count."""
    lines = [line for line in (text or "").strip().splitlines() if line.strip()]
    return bool(lines) and mark in lines[-1]


def work_list(edits: list, commands: list[str]) -> str:
    """What a step changed and ran, from the agent's own tool calls: fast, and nothing of the other tasks."""
    files = list(dict.fromkeys(path for path, _ in edits))
    lines = [f"файл: {path}" for path in files[:40]] + [f"$ {cmd[:200]}" for cmd in commands[-30:]]
    if len(files) > 40 or len(commands) > 30:
        lines.append("…")
    return "\n".join(lines) or "(ничего)"


def other_agent(agent: str) -> str:
    return "codex" if agent == "claude" else "claude"


class DuoRun(Run):
    """A task of "Вместе": the agents take turns, one process at a time, under one panel."""

    def __init__(self, chat_id: int, sources: list, duo: dict) -> None:
        super().__init__(chat_id, DUO, sources)
        self.duo = duo               # the progress, saved with the task: step, sessions, what was said so far
        self.agent = ""              # "claude" or "codex": whose process runs now
        self.doing = ""              # what the panel says
        self.stash: list = []        # (text, message) written while no Claude was listening: the next step gets them
        self.closing = False         # the last step is over: a message now is a new task
        self.outs: dict = {}         # agent -> (reset time or None, limit type | "error" | "skip"): out, in this run
        self.errors: dict = {}
        self.waits = ""              # the agent the paused task waits for
        self.skip: tuple[str, str] | None = None  # the paused task's button: (label, the agent not to wait for)
        self.known: set = set()      # out of limits from before this run: the prompt and the result say so

    def title(self) -> str:
        return f"🤝 {self.doing}" if self.doing else brain_label(DUO)

    def remember_session(self, session: str | None) -> None:
        if session and self.agent and session != self.duo["sessions"].get(self.agent):
            self.duo["sessions"][self.agent] = session
            save_state()
        self.session = session or self.session


async def run_duo(run: DuoRun, bot, outbox: Path, resumed: bool, say, on_turn) -> tuple[bool, str, dict | None, dict]:
    """Claude does the task, Codex reviews it and suggests fixes, Claude makes the final version; every step is shown
    in the chat. An agent out of limits for long (a weekly limit, say) hands everything over to the other one: Codex
    does the task and the result, or Claude does it without the review; Claude takes the lead back once it can. A
    shorter limit is waited out (Codex meanwhile prepares notes for Claude); both out: the one back sooner goes on.
    A paused task goes on from the same step: the progress lives in run.duo, saved with the task.
    Returns (ok, the final answer, the pair of sessions, trace); waiting for a limit: trace["limit"] is set."""
    duo = run.duo
    st = chat_state(run.chat_id)
    names = {"claude": MODELS[DUO_LEAD][0], "codex": MODELS[DUO_HELPER][0]}
    other = other_agent
    trace: dict = {"commands": [], "edits": [], "tools": Counter(), "limit": None}
    note = DUO_RESUMED if resumed else ""

    def task() -> str:
        return (run.checkpoint or {}).get("prompt", "")

    def sessions() -> dict | None:
        return dict(duo["sessions"]) or None

    def roles(lead: str) -> str:
        helper = other(lead)
        return DUO_ROLES.format(lead=names[lead], lead_vendor=DUO_VENDORS[lead],
                                helper=names[helper], helper_vendor=DUO_VENDORS[helper])

    def no_net(agent: str) -> str:
        return DUO_NO_NET if agent == "codex" else ""

    def why(agent: str) -> str:
        if agent not in run.outs:
            return "недоступен"
        reset, kind = run.outs[agent]
        if kind in ("error", "skip"):
            return "ошибка" if kind == "error" else "не ждали лимит"
        return f"{kind_label(kind)} до {fmt_vn(reset)}" if reset else kind_label(kind)

    def detail(agent: str) -> str:
        """For a failure (not a limit): its first line, so the user sees what went wrong."""
        first = next((line.strip() for line in run.errors.get(agent, "").splitlines() if line.strip()), "")
        return f" ({first[:150]})" if first and run.outs.get(agent, (None, ""))[1] == "error" else ""

    def available(agent: str) -> bool:
        if agent not in run.outs:
            if duo.get("skip") == agent or (agent == "codex" and duo.get("skip_review")):
                run.outs[agent] = (None, "skip")     # the owner chose not to wait for it
            elif known := known_limit(st, agent):
                run.outs[agent] = known              # no use starting it only to hear the same
                run.known.add(agent)
        return agent not in run.outs

    def limited(agent: str) -> bool:
        return agent in run.outs and run.outs[agent][1] not in ("error", "skip")

    def gone(agent: str) -> bool:
        """Out for long, or not waited for: the other one does its part."""
        if agent not in run.outs:
            return False
        reset, kind = run.outs[agent]
        return kind == "skip" or (kind != "error" and limit_is_long(reset, kind))

    def back_at(agent: str) -> float:
        reset = run.outs[agent][0]
        return reset.timestamp() if reset else time.time() + UNKNOWN_RESET_RETRY

    def more() -> bool:
        return bool(run.stash or duo.get("more"))

    def head(finisher: str) -> str:
        """Who did what, for the result."""
        drafter = duo.get("drafter") or "claude"
        if duo.get("review"):
            who = f"{names[drafter]} + {names[duo.get('reviewer') or other(drafter)]}"
            if finisher != drafter:
                who += f", итог за {names[finisher]} (у {names[drafter]} {why(drafter)})"
        elif finisher == drafter:
            who = f"{names[finisher]} без ревью {names[other(finisher)]} ({duo.get('no_review') or why(other(finisher))})"
        else:
            who = f"{names[drafter]}, итог за {names[finisher]} без ревью (у {names[drafter]} {why(drafter)})"
        return f"🤝 Мы закончили · {who}"

    def finish(text: str, finisher: str) -> None:
        duo.update(step="done", final=text, head=head(finisher), lead=finisher)
        save_state()

    async def tell(agent: str, plan: str) -> None:
        """Once a task: why an agent drops out, and who does its part instead. Not for a limit known before (the prompt
        and the result say it), nor when the owner chose not to wait (the button has said it)."""
        told = duo.setdefault("told", [])
        if agent in told or agent in run.known or run.outs.get(agent, (None, ""))[1] == "skip":
            return
        told.append(agent)
        save_state()
        await say(f"⛔️ {names[agent]}: {why(agent)}{detail(agent)} · {plan}")

    async def step(agent: str, prompt: str, doing: str) -> tuple[bool, str, dict]:
        nonlocal note
        run.agent, run.doing, run.session, run.proc = agent, doing, None, None
        run.untaken.clear()
        taken, run.stash = run.stash, []
        texts = duo.pop("more", []) + [t for t, _ in taken]
        if texts:
            prompt = (prompt + "\n\n" if prompt else "") + DUO_MORE.format(text="\n\n".join(texts))
        prompt = note + prompt
        await edit_panel(bot, run)
        for _, m in taken:
            await react(m, "👌")
        session = duo["sessions"].get(agent)
        try:
            if agent == "claude":
                _, model, effort = MODELS[DUO_LEAD]
                ok, text, _, tr = await run_claude(run, prompt, session, model, effort, outbox, on_turn)
                hit_limit = bool(tr.get("limit")) or (not ok and is_limit_error(text))
            else:
                ok, text, _, tr = await run_codex(run, prompt, session, outbox, mkey=DUO_HELPER)
                hit_limit = bool(tr.get("limit"))
        except Exception as e:
            log.exception("A step of a duo task failed")
            ok, text, hit_limit, tr = False, f"{type(e).__name__}: {e}", False, {"commands": [], "edits": [], "tools": {}}
        run.proc = None
        trace["commands"] += tr["commands"]
        trace["edits"] += tr["edits"]
        trace["tools"].update(tr["tools"])
        if ok:
            note = ""
            forget_limit(st, agent)
            return True, text, tr
        if texts:                      # not taken in after all: the next step gets them, even after a pause
            duo["more"] = texts
        if not run.stopped and not shutting_down:
            if hit_limit:
                info = tr.get("limit")
                run.outs[agent] = (limit_reset(text, info), limit_type(text, info))
                note_limit(st, agent, *run.outs[agent])
            else:
                run.outs[agent] = (None, "error")
            run.errors[agent] = text
            save_state()
        return False, text, tr

    def wait_for(agent: str, plan: str, skip: tuple[str, str] | None = None) -> tuple[bool, str, dict | None, dict]:
        """Nobody can do the step now: the task waits for `agent` and goes on from this very step."""
        if run.stash:                  # written meanwhile: kept with the task for the step after the pause
            duo["more"] = duo.get("more", []) + [t for t, _ in run.stash]
            run.stash = []
        save_state()
        run.waits, run.skip = agent, skip
        reset = run.outs[agent][0]
        trace["limit"] = {"provider": "duo", **({"resetsAt": reset.timestamp()} if reset else {})}
        outs = [a for a in (agent, other(agent)) if limited(a)]
        why_line = ", ".join(f"у {names[a]} {why(a)}" + ("" if run.outs[a][0] else " (время сброса неизвестно)") for a in outs)
        if any(run.outs[a][0] for a in outs):
            why_line += " (по Вьетнаму)"
        return False, "\n".join([f"⛔️ Пауза: {why_line}", plan, "🔁 Продолжим автоматически"]), sessions(), trace

    def wait_lead(agent: str) -> tuple[bool, str, dict | None, dict]:
        if limited("claude") and limited("codex"):
            return wait_for(agent, f"Продолжит {names[agent]}: освободится раньше")
        plan = f"Итог за {names[agent]}, ждём его" if agent == (duo.get("lead") or "claude") else f"Продолжит {names[agent]}"
        return wait_for(agent, plan, (f"⏩ Без {names[agent]}", agent) if available(other(agent)) else None)

    def failed(agent: str) -> tuple[bool, str, dict | None, dict]:
        """An agent failed (not a limit) where nobody can take its place: the task ends with the error."""
        return False, f"{names[agent]}: {run.errors.get(agent, '')[-1500:]}", sessions(), trace

    def lead_step(lead: str | None) -> tuple[str, str]:
        """("run" | "wait" | "fail", agent): who does a step of the lead. The lead (before the draft: Claude) does it;
        gone for long, it hands everything over to the other one, and Claude takes over from Codex whenever it can.
        Claude out for a short while is waited for; both out of limits: the one back sooner goes on."""
        first = lead or "claude"
        second = other(first)
        if available(first):
            return "run", first
        if available(second) and (gone(first) or second == "claude"):
            return "run", second
        if run.outs[first][1] == "error":
            return "fail", first
        if available(second):              # Claude, back within hours: the task waits for its lead
            return "wait", first
        if not limited(second):            # the other one failed, or isn't waited for
            return ("wait", first) if limited(first) else ("fail", second)
        if not limited(first):
            return "wait", second
        return "wait", first if back_at(first) <= back_at(second) else second

    def takeover(lead: str, agent: str) -> str:
        """The prompt for the one who finishes the work of a lead who is gone."""
        reviewed = bool(duo.get("review")) and (duo.get("reviewer") or other(lead)) == agent
        path = transcript(lead, duo["sessions"].get(lead))
        return DUO_TAKEOVER.format(
            lead=names[lead], why=why(lead), review_note=DUO_TAKEOVER_REVIEWED if reviewed else DUO_TAKEOVER_UNREVIEWED,
            no_net=no_net(agent), task=task(), files=duo.get("draft_work") or "(ничего)",
            draft=duo.get("draft") or "(пусто)", log=DUO_LOG.format(lead=names[lead], path=path) if path else "")

    while not run.stopped and not shutting_down:
        current = duo["step"]
        if current == "draft":
            action, agent = lead_step(None)
            if action == "fail":
                return failed(agent)
            if action == "wait":
                if agent == "claude" and not duo.get("prep") and available("codex"):   # the wait isn't lost: notes for the lead
                    ok, text, _ = await step("codex", DUO_PREP.format(
                        roles=roles("claude"), lead=names["claude"], why=why("claude"), task=task()),
                        f"{names['codex']} готовит заметки")
                    if run.stopped or shutting_down:
                        break
                    if ok:
                        duo["prep"] = text
                        save_state()
                        await say(text, f"🔍 {names['codex']} · заметки, пока {names['claude']} недоступен ({why('claude')})")
                return wait_lead(agent)
            helper = other(agent)
            if agent == "claude":
                help_text = DUO_HELP.format(helper=names["codex"], codex=CODEX_BIN,
                                            helper_model=CODEX_MODELS[DUO_HELPER][1]) if available("codex") else ""
                prompt = DUO_DRAFT.format(roles=roles("claude"), help=help_text, no_net="", pending=DUO_PENDING, task=task())
                if duo.get("prep"):
                    prompt += DUO_PREP_NOTES.format(helper=names["codex"], prep=duo["prep"])
            else:                      # Claude is gone for long: Codex does it all
                await tell("claude", f"задачу делает {names['codex']}")
                roles_text = DUO_ALONE.format(usual=names["claude"], usual_vendor=DUO_VENDORS["claude"],
                                              you=names["codex"], you_vendor=DUO_VENDORS["codex"], why=why("claude"))
                prompt = DUO_DRAFT.format(roles=roles_text, help="", no_net=DUO_NO_NET, pending=DUO_PENDING, task=task())
            ok, text, tr = await step(agent, prompt, f"{names[agent]} делает")
            if run.stopped or shutting_down:
                break
            if ok:
                duo.update(step="review", lead=agent, drafter=agent, draft=text,
                           draft_work=work_list(tr["edits"], tr["commands"]))
                save_state()
                reviewed = available(helper) or (limited(helper) and not gone(helper))
                await say(text, f"🧠 {names[agent]} · черновик" + (f" → ревью {names[helper]}" if reviewed else ""))
        elif current == "review":
            drafter = duo.get("drafter") or "claude"
            reviewer = other(drafter)
            if available(reviewer):
                ok, text, tr = await step(reviewer, DUO_REVIEW.format(
                    roles=roles(drafter), lead=names[drafter], lgtm=DUO_LGTM, changes=DUO_CHANGES, task=task(),
                    files=duo.get("draft_work") or "(ничего)", draft=duo.get("draft") or "(пусто)"),
                    f"{names[reviewer]} проверяет")
                if run.stopped or shutting_down:
                    break
                if ok:
                    lgtm = ends_with(text, DUO_LGTM) and not ends_with(text, DUO_CHANGES)
                    duo.update(review=text, reviewer=reviewer,
                               review_edits=list(dict.fromkeys(path for path, _ in tr["edits"])))
                    await say(text, f"🔍 {names[reviewer]} · " + ("замечаний нет" if lgtm else f"ревью → итог {names[drafter]}"))
                    if lgtm and not ends_with(duo.get("draft"), DUO_PENDING) and not more():
                        finish(duo.get("draft") or "", drafter)
                    else:
                        duo["step"] = "final"
                        save_state()
                    continue
            if limited(reviewer) and not gone(reviewer):   # the review is what makes it better than one alone: worth the wait
                return wait_for(reviewer, f"Ждём ревью {names[reviewer]}", ("⏩ Без ревью", reviewer))
            await tell(reviewer, f"ревью не будет, итог за {names[drafter]}")
            duo.update(step="final", review=None, no_review=why(reviewer))
            save_state()
        elif current == "final":
            drafter = duo.get("drafter") or "claude"
            action, agent = lead_step(duo.get("lead") or drafter)
            if action == "fail":
                return failed(agent)
            if action == "wait":
                return wait_lead(agent)
            if agent == drafter:
                helper = other(agent)
                if duo.get("review"):
                    edits = duo.get("review_edits")
                    touched = DUO_TOUCHED.format(helper=names[helper], files="\n".join(edits)) if edits else ""
                    prompt = DUO_FINAL.format(helper=names[helper], review=duo["review"], touched=touched, no_net=no_net(agent))
                else:
                    prompt = DUO_SELF_REVIEW.format(helper=names[helper], why=duo.get("no_review") or why(helper),
                                                    no_net=no_net(agent))
                doing = f"{names[agent]} доделывает"
            else:                      # the one who made the draft is gone: the other one finishes it
                await tell(drafter, f"итог за {names[agent]}")
                prompt, doing = takeover(drafter, agent), f"{names[agent]} доделывает за {names[drafter]}"
            ok, text, _ = await step(agent, prompt, doing)
            if run.stopped or shutting_down:
                break
            if ok:
                finish(text, agent)
        else:                          # done; something written after the last step: the lead answers it too
            if more():
                lead = duo.get("lead") or "claude"
                action, agent = lead_step(lead)
                if action == "fail":
                    return failed(agent)
                if action == "wait":
                    return wait_lead(agent)
                prompt = "" if agent == lead else DUO_TAKEOVER_MORE.format(
                    lead=names[lead], why=why(lead), no_net=no_net(agent), task=task(), final=duo.get("final") or "(пусто)")
                ok, text, _ = await step(agent, prompt, f"{names[agent]} отвечает")
                if run.stopped or shutting_down:
                    break
                if ok:
                    duo["lead"] = agent
                    save_state()
                    await say(f"🧠 {names[agent]}\n\n{text}")
                continue
            run.closing = True
            return True, duo.get("final") or "", sessions(), trace
    return False, "", sessions(), trace


async def ticker(message, started: float, stop: asyncio.Event, title: str) -> None:
    i = 0
    last = ""
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=UPDATE_INTERVAL)
            break
        except asyncio.TimeoutError:
            pass
        i += 1
        text = f"{title}\n{CLOCKS[i % len(CLOCKS)]} Прошло: {fmt_duration(time.monotonic() - started)}"
        if text == last:
            continue
        try:
            await message.edit_text(text)
            last = text
        except RetryAfter as e:
            await asyncio.sleep(e.retry_after)
        except BadRequest:
            pass


async def keep_typing(reply_to, stop: asyncio.Event) -> None:
    """Shows "typing…" in the chat header like a person would, for as long as the task runs."""
    while not stop.is_set():
        try:
            await reply_to.get_bot().send_chat_action(reply_to.chat_id, ChatAction.TYPING)  # lasts ~5 s, so repeat every 4 s
        except TelegramError:
            pass
        try:
            await asyncio.wait_for(stop.wait(), timeout=4)
        except asyncio.TimeoutError:
            pass


def is_allowed(update: Update) -> bool:
    """Only the owner, only in a private chat with the bot."""
    user, chat = update.effective_user, update.effective_chat
    return bool(user and chat and user.id == ALLOWED_USER_ID and chat.id == ALLOWED_USER_ID and chat.type == "private")


def reject(update: Update) -> bool:
    if is_allowed(update):
        return False
    user = update.effective_user
    log.warning("Rejected update from %s", user and user.id)
    journal.event(f"🚫 Чужой пользователь id={user and user.id} @{user and user.username} — проигнорирован")
    return True


# ---------- "Покодим?" prompt with mode and model buttons ----------

MODES = {
    "continue": "Продолжаем текущую сессию",
    "new": "Новая сессия",
}
MODE_BUTTONS = {"new": "/new", "continue": "--continue"}  # also sets button order
AGY = "agy"
# key: (button label, agy --model, label in the task's signature)
AGY_MODELS = {
    AGY: ("agy", AGY_MODEL, "Gemini 3.8 Flash High"),
    "agy_medium": ("agy medium", "gemini-4-hydrogen-medium", "Gemini 4 Hydrogen Medium"),
    "agy_max": ("agy max", "gemini-4-hydrogen-xhigh", "Gemini 4 Hydrogen XHigh"),
}

CODEX_MODELS = {
    "codex_fast": ("Luna low", "gpt-6-luna", "low"),
    "codex_work": ("Sol medium", "gpt-6.2-sol", "medium"),
    "codex_sol_max": ("Sol ultra", "gpt-6.2-sol", "ultra"),  # ultra is Codex's highest effort
    "codex_max": ("Astra ultra", "gpt-6.2-astra", "ultra"),
}
# "🤝 Вместе": two agents on one task. The lead does the work and writes the code (on this server only Claude has the
# network and full access); the helper reviews, suggests, runs checks, and leaves the task's files to the lead.
DUO = "duo"
DUO_LEAD, DUO_HELPER = "opus_max", "codex_max"

# key: (button label, --model, --effort)
MODELS = {
    "sonnet": ("Sonnet", "sonnet", "medium"),
    "sonnet_max": ("Sonnet max", "sonnet", "max"),
    "opus_high": ("Opus high", "opus", "high"),
    "opus_max": ("Opus max", "opus", "max"),
    "fable_medium": ("Fable medium", "fable", "medium"),
    "fable_high": ("Fable high", "fable", "high"),
    **CODEX_MODELS,
    **{key: (label, model, "") for key, (label, model, _) in AGY_MODELS.items()},  # Antigravity
}
MODELS[DUO] = (f"{MODELS[DUO_LEAD][0]} + {MODELS[DUO_HELPER][0]}", "", "")
MODEL_ROWS = [[DUO], ["sonnet", "sonnet_max"], ["opus_high", "opus_max"], ["fable_medium", "fable_high"],
              list(CODEX_MODELS), list(AGY_MODELS)]  # the buttons, row by row
# The owner asked for Fable only up to and including this day (Vietnam time); then its buttons go away by
# themselves, a chosen Fable falls back to the default, and so does a task resumed after a usage limit.
MODEL_UNTIL = {"fable_medium": date(2026, 11, 17), "fable_high": date(2026, 11, 17)}
DEFAULT_MODEL = "opus_high"
# Out of limits for long, a task of one agent can go to the other one: the model in the same place of its row.
COUNTERPARTS = {"sonnet": "codex_fast", "sonnet_max": "codex_sol_max", "opus_high": "codex_work", "opus_max": "codex_max"}
COUNTERPARTS.update({codex: claude for claude, codex in COUNTERPARTS.items()},
                    fable_medium="codex_max", fable_high="codex_max")


def today_vn() -> date:
    return datetime.now(VN_TZ).date()


def model_available(mkey: str) -> bool:
    if mkey == DUO:
        return model_available(DUO_LEAD) and model_available(DUO_HELPER)
    until = MODEL_UNTIL.get(mkey)
    return mkey in MODELS and (until is None or today_vn() <= until)


def session_key(mkey: str) -> str:
    """Claude sessions and agy conversations are separate: each engine continues its own. "Вместе" keeps a pair
    of its own (Claude's and Codex's), so it runs next to the ordinary tasks of both."""
    if mkey in CODEX_MODELS:
        return "codex_session"
    if mkey == DUO:
        return "duo_session"
    return "agy_session" if mkey in AGY_MODELS else "session"


def model_key(st: dict) -> str:
    key = st.get("model")
    return key if model_available(key) else DEFAULT_MODEL


def brain_label(mkey: str) -> str:
    _, model, effort = MODELS[mkey]
    if mkey == DUO:
        return f"🤝 {MODELS[DUO][0]}"
    if mkey in CODEX_MODELS:
        return f"🧠 {MODELS[mkey][0]} · {model}"
    return f"🛸 agy · {AGY_MODELS[mkey][2]}" if mkey in AGY_MODELS else f"🧠 {model.capitalize()} {effort}"


def button_label(mkey: str) -> str:
    if mkey in AGY_MODELS:
        return "🛸 " + MODELS[mkey][0]
    return "🤝 Вместе" if mkey == DUO else MODELS[mkey][0]


def btw_label(mkey: str) -> str:
    """Who answers a side question: Claude's models answer it at BTW_EFFORT, so without the effort of the task."""
    mkey = DUO_LEAD if mkey == DUO else mkey
    return MODELS[mkey][0] if mkey in CODEX_MODELS or mkey in AGY_MODELS else MODELS[mkey][1].capitalize()


def prompt_markup(st: dict) -> tuple[str, InlineKeyboardMarkup | None]:
    """Mode buttons are shown only when there is a session to continue."""
    current = model_key(st)
    has_session = bool(st.get(session_key(current)))
    mode = st["mode"] if has_session else "new"
    text = f"👨‍💻 Покодим?\n\n{MODES[mode]}\n{brain_label(current)}"
    if limits := limits_line(st):
        text += f"\n\n{limits}"
    rows = []
    if has_session:
        rows.append([
            InlineKeyboardButton(("✅ " if key == mode else "") + label, callback_data=f"mode:{key}")
            for key, label in MODE_BUTTONS.items()
        ])
    for keys in MODEL_ROWS:
        row = [
            InlineKeyboardButton(("✅ " if key == current else "") + button_label(key), callback_data=f"model:{key}")
            for key in keys if model_available(key)
        ]
        if row:
            rows.append(row)
    return text, InlineKeyboardMarkup(rows)


async def delete_prompt(bot, chat_id: int) -> None:
    st = chat_state(chat_id)
    msg_id = st.get("prompt_msg")
    if msg_id:
        st["prompt_msg"] = None
        save_state()
        try:
            await bot.delete_message(chat_id, msg_id)
        except TelegramError:
            pass


async def send_prompt(bot, chat_id: int, silent: bool = False) -> None:
    await delete_prompt(bot, chat_id)
    st = chat_state(chat_id)
    text, markup = prompt_markup(st)
    msg = await bot.send_message(chat_id, text, reply_markup=markup, disable_notification=silent)
    st["prompt_msg"] = msg.message_id
    save_state()


async def refresh_prompt(bot, chat_id: int) -> None:
    """After a restart: update the existing prompt in place instead of re-sending it.

    The service is also restarted by the system (e.g. needrestart after unattended upgrades),
    and a delete + send each time would ping the user for nothing.
    """
    st = chat_state(chat_id)
    msg_id = st.get("prompt_msg")
    if msg_id:
        text, markup = prompt_markup(st)
        try:
            await bot.edit_message_text(text, chat_id, msg_id, reply_markup=markup)
            return
        except BadRequest as e:
            if "not modified" in str(e).lower():
                return
    await send_prompt(bot, chat_id, silent=True)


# The watch scripts (GitHub, payouts, PoC votes, Bitfury) write to this chat too, and their messages push the buttons
# up, out of reach (asked for 26.11.2026: «когда пришёл чужой комментарий в Гите, как-то сложнее выбрать, каким агентом
# делать следующую задачу»). Each of them puts the id of the message it sent into this file, and the bot brings the
# buttons back down under it: those of the running tasks, or the prompt.
BUMP_FILE = BOT_DIR / ".bump"
BUMP_INTERVAL = 3                      # seconds between looks at the file
bump_lock = asyncio.Lock()
bumped = 0                             # the last message the buttons were brought under


async def move_prompt(bot, chat_id: int) -> None:
    """The prompt again, at the bottom. The new one goes first: if Telegram is out of reach, the old one stays."""
    st = chat_state(chat_id)
    old = st.get("prompt_msg")
    text, markup = prompt_markup(st)
    msg = await bot.send_message(chat_id, text, reply_markup=markup, disable_notification=True)
    if st.get("prompt_msg") != old or chat_pending.get(chat_id):   # a task has taken the prompt away meanwhile
        old = msg.message_id
    else:
        st["prompt_msg"] = msg.message_id
        save_state()
    try:
        await bot.delete_message(chat_id, old)
    except TelegramError:
        pass


async def bring_down(bot, below: int) -> None:
    """The buttons go under message `below`."""
    global bumped
    async with bump_lock:
        if below <= bumped:
            return
        chat_id = ALLOWED_USER_ID
        try:
            for run in [r for r in active_runs.values() if r.chat_id == chat_id and r.panel and r.panel < below]:
                await show_panel(bot, run)
            prompt = chat_state(chat_id).get("prompt_msg")
            if prompt and prompt < below and not chat_pending.get(chat_id):
                await move_prompt(bot, chat_id)
        except NetworkError as e:      # Telegram is out of reach for a moment: the next look tries again
            log.info("Buttons not brought down: %s", e)
            return
        except TelegramError as e:
            log.warning("Buttons not brought down: %s", e)
        bumped = below


async def bump_watch(context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        below = int(BUMP_FILE.read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return
    if below > bumped and not bump_lock.locked():
        context.application.create_task(bring_down(context.bot, below))


async def notify_stranger_start(bot, update: Update) -> None:
    """Tell the owner who pressed Start without access."""
    user = update.effective_user
    if not user:
        return
    lines = ["🚫 Кто-то нажал Старт в кодер-боте"]
    if user.username:
        lines.append(f"@{user.username}")
    name = " ".join(x for x in (user.first_name, user.last_name) if x)
    if name:
        lines.append(f"Имя: {name}")
    lines.append(f"id: {user.id}")
    if user.language_code:
        lines.append(f"Язык: {user.language_code}")
    if user.is_premium:
        lines.append("Premium")
    try:
        await bot.send_message(ALLOWED_USER_ID, "\n".join(lines))
    except TelegramError:
        log.exception("Could not notify about a stranger")


async def handle_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if reject(update):
        if update.effective_user and update.effective_user.id != ALLOWED_USER_ID:
            await notify_stranger_start(context.bot, update)
        return
    try:
        await update.message.delete()
    except TelegramError:
        pass
    await send_prompt(context.bot, update.effective_chat.id)


def set_mode(chat_id: int, mode: str) -> None:
    st = chat_state(chat_id)
    st["mode"] = mode
    save_state()


async def handle_mode_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/new and /continue: switch mode and show a fresh prompt."""
    if reject(update):
        return
    chat_id = update.effective_chat.id
    command = update.message.text.split()[0].lstrip("/").split("@")[0]
    set_mode(chat_id, command)
    journal.event(f"⌨️ /{command}")
    try:
        await update.message.delete()
    except TelegramError:
        pass
    await send_prompt(context.bot, chat_id)


async def handle_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if reject(update):
        return  # no query.answer(): stay silent, like a dead bot
    chat_id = query.message.chat.id
    st = chat_state(chat_id)
    kind, _, value = query.data.partition(":")
    if value not in {"mode": MODES, "model": MODELS}.get(kind, {}):
        await query.answer()
        return
    if query.message.message_id != st.get("prompt_msg"):
        # stale prompt left over from an earlier run
        await query.answer("Это сообщение устарело")
        try:
            await query.message.delete()
        except TelegramError:
            pass
        return

    if kind == "model" and not model_available(value):  # the prompt was shown before the model's last day ended
        text, markup = prompt_markup(st)
        try:
            await query.edit_message_text(text, reply_markup=markup)
        except BadRequest:
            pass
        until = MODEL_UNTIL.get(value)
        await query.answer(f"{MODELS[value][0]} был доступен до {until:%d.%m} включительно" if until
                           else f"{MODELS[value][0]} сейчас недоступен")
        return

    if kind == "mode":
        set_mode(chat_id, value)
        label = MODES[value]
    else:
        st["model"] = value
        save_state()
        label = MODELS[value][0]
    journal.event(f"🔘 Кнопка: {MODE_BUTTONS.get(value) if kind == 'mode' else label}")
    text, markup = prompt_markup(st)
    try:
        await query.edit_message_text(text, reply_markup=markup)
    except BadRequest:
        pass  # same button pressed again — nothing changed
    await query.answer(label)


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if reject(update):
        return
    await submit(update.message, context, update.message.text)


async def submit(
    message, context: ContextTypes.DEFAULT_TYPE, prompt: str, sources: list | None = None,
    log_text: str | None = None, attachments: list[str] | None = None,
) -> None:
    """Whatever the user sends: an answer to a pressed button, a follow-up for the running task, or a new task.
    agy takes no follow-ups, and Claude's input closes when it is done: then the message waits for its turn."""
    chat_id = message.chat.id
    st = chat_state(chat_id)
    pressed, target, mkey = asking.pop(chat_id, (None, None, None))
    mkey = mkey or model_key(st)
    slot = target if pressed in PANEL_ASKS and target else session_key(mkey)   # "new": target is the model
    run = active_runs.get((chat_id, slot))
    question = btw_question.pop(chat_id, None)
    if question:
        try:
            await question.delete()
        except TelegramError:
            pass
    if pressed == "btw":
        await ask_btw(message, context, prompt, sources, attachments, mkey=mkey, slot=slot)
    elif pressed == "new":             # "👥 Ещё агент": a task of its own, next to the running ones
        for other in list(active_runs.values()):
            if other.chat_id == chat_id and other.picking:
                other.picking = None
                await edit_panel(context.bot, other)
        await run_task(message, context, prompt, sources=sources, log_text=log_text, attachments=attachments, mkey=mkey,
                       parallel=True)
    elif run and (run.accepting or (isinstance(run, DuoRun) and not run.closing)):
        run.follow_ups.append(prompt)
        if run.checkpoint is not None:
            run.checkpoint["prompt"] += "\n\nДополнение пользователя: " + prompt
            save_state()
        run.sources.extend(sources if sources is not None else [message])
        said = prompt if isinstance(run, DuoRun) or is_lane(run.slot) else take_lane_notes(st, run.slot) + prompt
        if run.accepting:
            run.write(said, message)
        else:                          # the helper is at work, or the step is changing: the next step gets it
            run.stash.append((said, message))
        await react(message, "👀")
        await show_panel(context.bot, run)
    else:                              # a new task; «➕» to a task that takes no more input: the next turn after it
        await run_task(message, context, prompt, sources=sources, log_text=log_text, attachments=attachments, mkey=mkey,
                       lane=slot if pressed == "more" and is_lane(slot) else None)


async def back_to_prompt(context, chat_id: int) -> None:
    """Nothing is left to do here: restart if the code changed, or show the prompt. Not in the middle of a task."""
    if not chat_pending.get(chat_id) and not await maybe_restart(context.application):
        await send_prompt(context.bot, chat_id)


async def handle_run_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if reject(update):
        return  # no query.answer(): stay silent, like a dead bot
    chat_id = query.message.chat.id
    run = next((r for r in active_runs.values() if r.chat_id == chat_id and r.panel == query.message.message_id), None)
    if not run:
        await query.answer("Это сообщение устарело")
        try:
            await query.message.delete()
        except TelegramError:
            pass
        return
    action, _, arg = query.data.partition(":")[2].partition(":")
    if asked(chat_id)[1] == run.slot or picked(run):
        asking.pop(chat_id, None)      # whatever this panel asked for is over: a new button was pressed
    run.picking = None
    note = None
    if action == "stop":
        journal.event("🔘 Кнопка: ⏹ Остановить")
        if not run.stopped:
            request_stop(run)
    elif action in PANEL_ASKS:
        asking[chat_id] = (action, run.slot, run.mkey)
    elif action == "agents":
        if free_agents(chat_id):
            run.picking = "?"
        else:
            note = "Все агенты заняты"
    elif action == "pick":
        if arg in MODELS and free_slot(chat_id, arg):
            run.picking = arg
            asking[chat_id] = ("new", arg, arg)
            journal.event(f"🔘 Кнопка: 👥 {MODELS[arg][0]}")
        else:
            run.picking, note = "?", "Этот агент уже занят"
    for other in active_runs.values():  # one question at a time: another panel that was asking is quiet again
        if other is not run and other.chat_id == chat_id and other.picking and not picked(other):
            other.picking = None
            await edit_panel(context.bot, other)
    await edit_panel(context.bot, run)
    await query.answer(note)


async def handle_btw(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/btw вопрос: an answer on the side, the running task doesn't notice."""
    if reject(update):
        return
    message = update.message
    chat_id = message.chat.id
    words = message.text.split(None, 1)
    if len(words) > 1:
        await ask_btw(message, context, words[1].strip())
        return
    mkey = model_key(chat_state(chat_id))
    asking[chat_id] = ("btw", session_key(mkey), mkey)
    if run := active_runs.get((chat_id, session_key(mkey))):
        await show_panel(context.bot, run)
    else:
        await delete_prompt(context.bot, chat_id)
        btw_question[chat_id] = await message.reply_text(PANEL_ASKS["btw"])


async def ask_btw(message, context, question: str, sources: list | None = None, attachments: list[str] | None = None,
                  mkey: str | None = None, slot: str | None = None) -> None:
    """Answer in a second process: Claude forks the session, sees everything said so far, and the fork is thrown
    away afterwards. agy can't fork a conversation, so there the question goes without the context."""
    global running_tasks
    chat_id = message.chat.id
    st = chat_state(chat_id)
    mkey = mkey or model_key(st)
    slot = slot or session_key(mkey)   # the task it is about: a second lane's task forks its own conversation
    run = active_runs.get((chat_id, slot))
    if run:
        mkey = run.mkey
    who = mkey                         # the model that answers
    if mkey == DUO:                    # "Вместе": the lead answers, from its side of the pair; out of limits, the other one
        sessions = run.duo["sessions"] if run else (st.get("duo_session") or {}) if st["mode"] == "continue" else {}
        agent = (run.duo.get("lead") if run else None) or "claude"
        if known_limit(st, agent) and not known_limit(st, other_agent(agent)):
            agent = other_agent(agent)
        who, session = DUO_LEAD if agent == "claude" else DUO_HELPER, sessions.get(agent)
    elif run:
        session = run.session
    else:
        session = st.get(session_key(mkey)) if st["mode"] == "continue" else None
    if run:
        await show_panel(context.bot, run)
    else:
        await delete_prompt(context.bot, chat_id)
    started = time.monotonic()
    outbox = OUTBOX_DIR / f"{datetime.now():%Y%m%d-%H%M%S}-{message.message_id}-btw"
    secrets = journal.find_secrets(question)
    answers: list[str] = []
    sent_files: list[str] = []
    marker = False

    def clean(text: str) -> str:
        nonlocal marker
        marker = marker or SECRET_MARKER in text
        return journal.redact(text.replace(SECRET_MARKER, "").strip(), secrets, aggressive=False)

    async def say(ok: bool, text: str) -> None:
        text = clean(text)
        answers.append(text)
        head = (f"💬 {btw_label(who)} · ⏱ {fmt_duration(time.monotonic() - started)}" if ok
                else f"❌ /btw не удалось · {btw_label(who)}")
        await reply_parts(message, f"{head}\n\n{text}")

    side = Run(chat_id, mkey, [])
    prompt = BTW_PROMPT.format(question=question)
    stop = asyncio.Event()
    tick = asyncio.create_task(keep_typing(message, stop))
    running_tasks += 1
    try:
        async with btw_slot:
            if who in CODEX_MODELS:
                ok, text, _, trace = await run_codex(side, prompt, session, outbox, side=True, timeout=BTW_TIMEOUT, mkey=who)
            elif who in AGY_MODELS:
                ok, text, _, trace = await run_agy(side, prompt, None, outbox, BTW_TIMEOUT)
            else:
                model = MODELS[who][1]
                ok, text, _, trace = await run_claude(
                    side, prompt, session, model, BTW_EFFORT, outbox, say, fork=True, timeout=BTW_TIMEOUT)
    except Exception as e:
        log.exception("Side question failed")
        ok, text, trace = False, f"{type(e).__name__}: {e}", {"commands": [], "edits": [], "tools": {}, "limit": None}
    finally:
        running_tasks -= 1
        stop.set()
        await tick
    if text:
        await say(ok, text)
    sent_files += await send_outbox(message, outbox, f"💬 {btw_label(who)}")
    delete_sources = marker or bool(secrets)
    deleted = 0
    if delete_sources:
        for m in (sources if sources is not None else [message]):
            try:
                await m.delete()
                deleted += 1
            except TelegramError as e:
                log.warning("Could not delete a message with a secret: %s", e)
    try:
        journal.task(
            task_id=f"{message.message_id} (/btw)", model=MODELS[mkey][0], session=session, new_session=session is None,
            user_text=question, attachments=attachments or [], commands=trace["commands"], edits=trace["edits"],
            other_tools=dict(trace["tools"]), changed=[], ok=ok, status="💬 /btw", answer="\n\n".join(answers),
            duration=fmt_duration(time.monotonic() - started), sent_files=sent_files,
            secret_extra=secrets + (journal.token_words(question) if delete_sources else []),
            secret_deleted=bool(delete_sources and deleted),
        )
    except Exception:
        log.exception("Could not write the journal")
    if run := active_runs.get((chat_id, slot)):
        await show_panel(context.bot, run)
    else:
        await back_to_prompt(context, chat_id)


# ---------- images and files ----------

albums: dict[str, list] = {}  # media_group_id -> messages collected so far


def safe_name(name: str) -> str:
    name = re.sub(r"[^\w.\-]+", "_", Path(name).name).strip("._")
    return name[:100] or "file"


async def download_attachment(message, bot) -> Path:
    if message.photo:
        file_id, name = message.photo[-1].file_id, "photo.jpg"  # last size is the largest
    else:
        file_id, name = message.document.file_id, safe_name(message.document.file_name or "file")
    UPLOADS_DIR.mkdir(mode=0o700, exist_ok=True)
    path = UPLOADS_DIR / f"{datetime.now():%Y%m%d-%H%M%S}-{message.message_id}-{name}"
    tg_file = await bot.get_file(file_id)
    await tg_file.download_to_drive(path)
    return path


async def handle_attachment(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if reject(update):
        return
    message = update.message
    group = message.media_group_id
    if group:
        # Telegram delivers an album as separate messages; gather them, the first one handles all
        if group in albums:
            albums[group].append(message)
            return
        albums[group] = [message]
        await asyncio.sleep(ALBUM_WAIT)
        messages = sorted(albums.pop(group), key=lambda m: m.message_id)
    else:
        messages = [message]

    try:
        paths = [await download_attachment(m, context.bot) for m in messages]
    except TelegramError as e:
        hint = " (боту в Telegram можно присылать файлы до 20 МБ)" if "too big" in str(e).lower() else ""
        await messages[0].reply_text(f"❌ Не удалось скачать файл: {e}{hint}")
        journal.event(f"❌ Не удалось скачать присланный файл: {e}")
        await back_to_prompt(context, messages[0].chat.id)
        return
    caption = "\n".join(m.caption for m in messages if m.caption) or "Посмотри на прикреплённые файлы."
    files = "\n".join(f"- {p}" for p in paths)
    prompt = f"{caption}\n\nПрикреплённые файлы (изображения и PDF открывай инструментом Read):\n{files}"
    await submit(
        messages[0], context, prompt, sources=messages,
        log_text="\n".join(m.caption for m in messages if m.caption), attachments=[str(p) for p in paths],
    )


# ---------- voice ----------

async def transcribe(path: Path) -> str:
    proc = await asyncio.create_subprocess_exec(
        sys.executable, str(BOT_DIR / "transcribe.py"), str(path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), TRANSCRIBE_TIMEOUT)
    except asyncio.TimeoutError:
        proc.kill()
        raise RuntimeError("расшифровка заняла слишком много времени")
    if proc.returncode != 0:
        raise RuntimeError(err.decode(errors="replace").strip().splitlines()[-1] if err.strip() else f"код {proc.returncode}")
    return out.decode(errors="replace").strip()


async def handle_voice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    global running_tasks
    if reject(update):
        return
    message = update.message
    chat_id = update.effective_chat.id
    await delete_prompt(context.bot, chat_id)
    audio = message.voice or message.audio

    started = time.monotonic()
    status = await message.reply_text("🎙 Расшифровываю голосовое…")
    stop = asyncio.Event()
    tick = asyncio.create_task(ticker(status, started, stop, "🎙 Расшифровываю голосовое…"))
    running_tasks += 1
    try:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "voice.ogg"
            tg_file = await context.bot.get_file(audio.file_id)
            await tg_file.download_to_drive(path)
            async with transcribe_slot:
                text = await transcribe(path)
        error = None if text else "в записи не удалось разобрать речь"
    except Exception as e:
        log.exception("Transcription failed")
        text, error = "", f"{type(e).__name__}: {e}" if not isinstance(e, RuntimeError) else str(e)
    finally:
        running_tasks -= 1
        stop.set()
        await tick
    try:
        await status.delete()
    except BadRequest:
        pass

    if error:
        journal.event(f"🎙 Голосовое не расшифровано: {error}")
        await message.reply_text(f"❌ Не удалось расшифровать голосовое: {error}")
        await back_to_prompt(context, chat_id)
        return

    duration = f"{audio.duration} с" if audio.duration is not None else "?"
    transcript_msg = await message.reply_text(
        f"🎙 Расшифровка (запись {duration}, расшифровка заняла {fmt_duration(time.monotonic() - started)}):\n{text}"
    )
    voice_note = f"🎙 голосовое {duration}, расшифровка:"
    if not VOICE_TO_CLAUDE and chat_id not in asking:  # a pressed button says what the voice message is for
        journal.event(f"{voice_note} {text}")
        await back_to_prompt(context, chat_id)
        return
    if message.caption:
        text = f"{message.caption}\n\n{text}"
    await submit(message, context, text, sources=[message, transcript_msg], log_text=f"{voice_note}\n{text}")


# ---------- running a task ----------

async def run_task(
    message, context: ContextTypes.DEFAULT_TYPE, prompt: str, sources: list | None = None,
    log_text: str | None = None, attachments: list[str] | None = None, resumed: dict | None = None, mkey: str | None = None,
    parallel: bool = False, lane: str | None = None,
) -> None:
    """`sources`: the user's messages (and bot echoes) to delete if they turn out to contain a secret.
    `log_text` / `attachments`: how the request appears in the journal (defaults to the prompt).
    `resumed`: the pending task being continued after a usage limit (see resume_task).
    `parallel`: «👥 Ещё агент» — if the model's engine is busy, the task runs in its second lane instead of waiting.
    `lane`: «➕ Вдогонку» to a task of that second lane: it waits for the task and goes on in its conversation."""
    chat_id = message.chat.id
    mkey = (resumed["model"] if resumed else mkey) or model_key(chat_state(chat_id))
    if not model_available(mkey):
        mkey = DEFAULT_MODEL
    engine = session_key(mkey)
    if resumed:                        # a task of the second lane goes on there
        slot = lane_slot(engine) if resumed.get("lane") and engine in LANE_ENGINES else engine
    elif lane and lane == lane_slot(engine):
        slot = lane
    else:
        lane = None
        slot = (free_slot(chat_id, mkey) if parallel else None) or engine
    await delete_prompt(context.bot, chat_id)
    lock = chat_locks.setdefault((chat_id, slot), asyncio.Lock())
    status = await message.reply_text(
        f"⏳ В очереди · {MODELS[mkey][0]}{lane_mark(slot)}: жду окончания предыдущей задачи…") if lock.locked() else None
    chat_pending[chat_id] = chat_pending.get(chat_id, 0) + 1
    try:
        async with lock:
            await _run_task_locked(message, context, prompt, sources, status, log_text, attachments or [], resumed, mkey,
                                   slot, follow=bool(lane))
    finally:
        chat_pending[chat_id] -= 1
    if not shutting_down and not chat_pending[chat_id] and not await maybe_restart(context.application):
        await send_prompt(context.bot, chat_id)


def turn_reply(ok: bool, text: str, elapsed: float, who: str) -> str:
    """Every message says who wrote it: several agents may be at work in the chat at once."""
    if ok:
        return f"✅ Выполнено · {who}\n⏱ Время выполнения: {fmt_duration(elapsed)}" + (f"\n\n{text}" if text else "")
    return f"❌ Не удалось выполнить · {who}\n⏱ Время работы: {fmt_duration(elapsed)}\n\n{text}"


def signed(reply: str, who: str) -> str:
    head, sep, body = reply.partition("\n")
    return f"{head} · {who}{sep}{body}"


async def _run_task_locked(
    message, context, prompt: str, sources: list | None, status, log_text, attachments, resumed: dict | None, mkey: str,
    slot: str | None = None, follow: bool = False,
) -> None:
    global running_tasks
    chat_id = message.chat.id
    st = chat_state(chat_id)
    if resumed and not any(p["id"] == resumed["id"] for p in st.get("resume", [])):
        return  # cancelled while waiting for the chat lock
    engine = session_key(mkey)
    slot = slot or engine
    lane = is_lane(slot)
    log_text = prompt if log_text is None else log_text
    fork_from = None                   # a second lane's task starts from a copy of the engine's conversation
    if mkey == DUO:
        resume = None                  # "Вместе" keeps its pair of sessions in the task's progress, see run_duo
    elif resumed:
        resume = resumed["session"]
    elif lane:
        if not follow:                 # a new task of the lane starts from the engine's conversation
            lane_sessions.pop((chat_id, slot), None)
        resume = lane_sessions.get((chat_id, slot))   # «➕»: the conversation of the lane's task before it
        main = st.get(engine) if st["mode"] == "continue" and not resume else None
        if main:                       # a copy of the engine's conversation, which goes on as it was
            fork_from = main
            prompt = LANE_FORK + prompt
    else:
        resume = st.get(engine) if st["mode"] == "continue" else None  # read after the queue: may have changed
        notes = take_lane_notes(st, engine)
        if resume:                     # a new conversation doesn't need them
            prompt = notes + prompt
    started = time.monotonic()
    started_wall = time.time() - 1
    if status:  # the queue notice: from now on "typing…" shows the task is running
        try:
            await status.delete()
        except BadRequest:
            pass

    outbox_name = (resumed or {}).get("outbox") or f"{datetime.now():%Y%m%d-%H%M%S}-{message.message_id}"
    outbox = OUTBOX_DIR / outbox_name
    checkpoint = dict(resumed or {
        "id": uuid.uuid4().hex, "chat": chat_id, "msg": message.message_id,
        "prompt": prompt, "log_text": log_text, "attachments": attachments,
    })
    checkpoint.update(session=resume, model=mkey, outbox=outbox_name)
    if lane:
        checkpoint["lane"] = 2
    run_sources = sources if sources is not None else [message]
    if mkey == DUO:
        if not checkpoint.get("duo"):
            pair = (st.get("duo_session") or {}) if st["mode"] == "continue" else {}
            checkpoint["duo"] = {"step": "draft", "sessions": dict(pair)}
        run = DuoRun(chat_id, run_sources, checkpoint["duo"])
    else:
        run = Run(chat_id, mkey, run_sources, slot)
    active_runs[chat_id, slot] = run
    spare_soon(context.bot)
    st.setdefault("active_by_engine", {})[slot] = run.checkpoint = checkpoint
    if resumed:
        st["resume"] = [p for p in st.get("resume", []) if p["id"] != resumed["id"]]
    save_state()
    new_session = not run.duo["sessions"] if mkey == DUO else resume is None
    answers: list[str] = []
    marker = False

    def all_prompts() -> str:
        return "\n\n".join([prompt, *run.follow_ups])

    def clean(text: str) -> str:
        """Make sure no key shows up in an answer, and note if Claude asks to delete the user's message."""
        nonlocal marker
        marker = marker or SECRET_MARKER in text
        text = strip_duo_marks(text.replace(SECRET_MARKER, "")) if mkey == DUO else text.replace(SECRET_MARKER, "")
        return journal.redact(text.strip(), journal.find_secrets(all_prompts()), aggressive=False)

    def author() -> str:
        if isinstance(run, DuoRun):
            return MODELS[DUO_HELPER if run.agent == "codex" else DUO_LEAD][0]
        return run.who()

    async def on_turn(ok: bool, text: str) -> None:
        """An answer while the task goes on: a follow-up is being worked on, or something runs in the background."""
        text = clean(text)
        answers.append(text)
        await reply_parts(message, turn_reply(ok, text, time.monotonic() - started, author()))
        await show_panel(context.bot, run)

    async def say(text: str, head: str | None = None) -> None:
        """A message of "Вместе" along the way: with a head, the text is folded under it."""
        text = clean(text)
        answers.append(f"{head}\n{text}" if head else text)
        try:
            await (reply_folded(message, head, text) if head else reply_parts(message, text))
        except TelegramError:
            log.exception("Could not show a step of the task")
        await show_panel(context.bot, run)

    stop = asyncio.Event()
    tick = asyncio.create_task(keep_typing(message, stop))
    running_tasks += 1
    try:
        await show_panel(context.bot, run)
        if mkey == DUO:
            ok, text, session, trace = await run_duo(run, context.bot, outbox, bool(resumed), say, on_turn)
        elif mkey in CODEX_MODELS:
            ok, text, session, trace = await run_codex(run, prompt, resume or fork_from, outbox, branch=bool(fork_from))
        elif mkey in AGY_MODELS:
            ok, text, session, trace = await run_agy(run, prompt, resume, outbox)
        else:
            ok, text, session, trace = await run_claude(run, prompt, resume or fork_from, *MODELS[mkey][1:], outbox,
                                                        on_turn, branch=bool(fork_from))
    except Exception as e:
        log.exception("Claude run failed")
        ok, text, session, trace = False, f"{type(e).__name__}: {e}", None, {
            "commands": [], "edits": [], "tools": {}, "limit": None}
    finally:
        running_tasks -= 1
        active_runs.pop((chat_id, slot), None)
        spare_soon(context.bot)
        if asked(chat_id)[1] == run.slot or picked(run):
            asking.pop(chat_id, None)
        stop.set()
        await tick
        await hide_panel(context.bot, run)
    if shutting_down and not run.stopped:
        # systemd signals the CLI and the bot together. Some CLIs exit successfully on SIGTERM.
        checkpoint.update(interrupted=True, not_before=0)
        st.setdefault("resume", []).append(checkpoint)
        st["active_by_engine"].pop(slot, None)
        save_state()
        return
    st["active_by_engine"].pop(slot, None)

    if session and lane:               # a second lane's conversation is its own: the engine's stays as it was
        lane_sessions[chat_id, slot] = session
    elif session:
        st[session_key(mkey)] = session
        if engine == session_key(model_key(st)):
            st["mode"] = "continue"

    # Secrets: delete the source messages and make sure the key never shows up in the reply
    text = clean(text)
    secrets = journal.find_secrets(all_prompts())
    delete_sources = marker or bool(secrets)
    # a secret of unknown format: hide the message's token-like words everywhere in the journal
    secret_extra = secrets + (journal.token_words(all_prompts()) if delete_sources else [])

    elapsed = time.monotonic() - started
    markup = None
    who = run.who()                    # every reply says who wrote it
    if lane and not run.stopped:
        note_lane(st, engine, who, checkpoint["log_text"], text)
    if run.stopped and not ok:
        status_word = "⏹ остановлено"
        reply = signed(f"⏹ Остановлено\n⏱ Время работы: {fmt_duration(elapsed)}", who)
    elif ok and mkey == DUO:
        status_word = "✅ выполнено"
        reply = f"{run.duo.get('head') or '🤝 Мы закончили'} · ⏱ {fmt_duration(elapsed)}" + (f"\n\n{text}" if text else "")
    elif ok:
        status_word = "✅ выполнено"
        reply = turn_reply(ok, text, elapsed, who)
        provider = provider_of(mkey)
        if provider and not (provider == "claude" and st.get("limit_kind") == "seven_day_opus" and MODELS[mkey][1] != "opus"):
            forget_limit(st, provider)     # it has just worked: whatever was noted about its limits is over
    elif trace.get("limit") or (mkey not in CODEX_MODELS and mkey not in AGY_MODELS and mkey != DUO and is_limit_error(text)):
        status_word = "⛔️ лимиты"
        follow_ups = [f"Дополнение пользователя: {t}" for t in run.follow_ups]
        info = trace.get("limit")
        if mkey == DUO:
            reset = datetime.fromtimestamp(info["resetsAt"], timezone.utc) if info.get("resetsAt") else None
            kind = ""
        else:
            reset, kind = limit_reset(text, info), limit_type(text, info)
        pending = add_pending(
            st, chat_id, message.message_id, "\n\n".join([resumed["prompt"] if resumed else prompt, *follow_ups]),
            resumed["log_text"] if resumed else (prompt if log_text is None else log_text),
            resumed["attachments"] if resumed else attachments, None if mkey == DUO else session or resume, mkey, reset,
            kind,
        )
        if lane:                       # it goes on in the second lane, in its own conversation
            pending["lane"] = 2
            save_state()
        rows = [[InlineKeyboardButton("✖️ Не продолжать автоматически", callback_data=f"resume_cancel:{pending['id']}")]]
        if mkey == DUO:
            pending.update(duo=run.duo, waits=run.waits)   # it goes on from the step where it stopped
            save_state()
            reply = f"{text}\n⏱ Время работы: {fmt_duration(elapsed)}"
            if run.skip:               # the owner may rather have it now: without the review, or without Claude
                label, agent = run.skip
                rows.insert(0, [InlineKeyboardButton(label, callback_data=f"duo_skip:{pending['id']}:{agent}")])
        else:
            reply = signed(limit_message(text, elapsed, info, auto_resume=True,
                                         provider=PROVIDER_NAMES[provider_of(mkey) or "claude"]), who)
            target = COUNTERPARTS.get(mkey)
            if (target and model_available(target) and limit_is_long(reset, kind)
                    and not out_for_long(st, provider_of(target))):
                # days of waiting: the other agent can take it over now, with what was done so far
                pending.update(handover=target, work=work_list(trace["edits"], trace["commands"]),
                               said=answers[-1][-2000:] if answers else "")
                save_state()
                rows.insert(0, [InlineKeyboardButton(f"➡️ Передать {MODELS[target][0]}",
                                                     callback_data=f"handover:{pending['id']}")])
        schedule_watch(context.application, pending["not_before"])
        markup = InlineKeyboardMarkup(rows)
    else:
        status_word = "❌ ошибка"
        reply = turn_reply(ok, text, elapsed, who)

    save_state()
    await reply_parts(message, reply, markup)
    sent_files = await send_outbox(message, outbox, f"📎 {who}")
    deleted = 0
    if delete_sources and run.sources:  # a resumed task's messages are long gone
        for m in run.sources:
            try:
                await m.delete()
                deleted += 1
            except TelegramError as e:
                log.warning("Could not delete a message with a secret: %s", e)
        await message.chat.send_message(
            "🔐 Сообщение с ключом удалено из чата" if deleted
            else "⚠️ Не удалось удалить сообщение с ключом — удалите его вручную"
        )

    try:
        roots = sorted({WORKDIR, str(Path.home()), "/etc"})
        changed = await asyncio.to_thread(journal.changed_files, roots, started_wall)
        journal_session = (session or {}).get("claude") if mkey == DUO else session or resume
        journal.task(
            task_id=str(message.message_id) + ((f" (передана от {MODELS.get(resumed['from'], ('?',))[0]})"
                                                if resumed.get("from") else " (автопродолжение)") if resumed else ""),
            model=who, session=journal_session, new_session=new_session,
            user_text="\n\n".join([prompt if log_text is None else log_text, *(f"➕ {t}" for t in run.follow_ups)]),
            attachments=attachments, commands=trace["commands"], edits=trace["edits"],
            other_tools=dict(trace["tools"]), changed=changed, ok=ok, status=status_word,
            answer="\n\n".join([*answers, text]).strip(), duration=fmt_duration(elapsed), sent_files=sent_files,
            secret_extra=secret_extra, secret_deleted=bool(delete_sources and deleted),
        )
    except Exception:
        log.exception("Could not write the journal")

async def send_file(message, path: Path, attempts: int = 3, caption: str | None = None) -> None:
    """Upload one file. The library's defaults (20 s to upload, 5 s to wait for
    Telegram's answer) are too short for multi-megabyte videos, so give each try
    minutes, and retry a timed-out upload a couple of times."""
    for attempt in range(1, attempts + 1):
        try:
            with path.open("rb") as f:
                await message.reply_document(
                    f, filename=path.name, caption=caption,
                    write_timeout=300, read_timeout=120, connect_timeout=30, pool_timeout=30,
                )
            return
        except (TimedOut, NetworkError) as e:
            if attempt == attempts:
                raise
            log.warning("Upload of %s failed (%s), retry %d", path.name, e, attempt)
            await asyncio.sleep(5 * attempt)


async def send_outbox(message, outbox: Path, caption: str | None = None) -> list[str]:
    """Send the files Claude left in the task's outbox, then remove it. Returns the names sent.
    `caption`: who made them, under each file."""
    sent: list[str] = []
    if not outbox.is_dir():
        return sent
    for path in sorted(p for p in outbox.rglob("*") if p.is_file()):
        size = path.stat().st_size
        try:
            if size == 0:
                await message.reply_text(f"⚠️ Файл {path.name} пустой — не отправлен")
            elif size > TG_SEND_LIMIT:
                await message.reply_text(f"⚠️ Файл {path.name} больше 50 МБ — Telegram не даст его отправить")
            else:
                await send_file(message, path, caption=caption)
                sent.append(f"{path.name} ({size // 1024} КБ)")
        except TelegramError as e:
            # keep the file so it can be resent instead of losing it with the outbox
            kept = OUTBOX_DIR / "failed" / f"{outbox.name}-{path.name}"
            kept.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(path), kept)
            log.warning("Could not send %s: %s (kept at %s)", path.name, e, kept)
            await message.reply_text(f"⚠️ Не удалось отправить {path.name}: {e}\nФайл сохранён на сервере: {kept}")
    shutil.rmtree(outbox, ignore_errors=True)
    return sent


# ---------- usage limits: watching them and finishing interrupted tasks ----------

USAGE_URL = "https://api.anthropic.com/api/oauth/usage"  # what Claude Code's /usage shows; costs no tokens
CREDENTIALS = Path.home() / ".claude" / ".credentials.json"
WATCH_INTERVAL = 5 * 60
UNKNOWN_RESET_RETRY = 30 * 60  # when Claude didn't say when the limit resets, try again after this
RESUME_PROMPT = (
    "Задача была прервана. Проверь, какие действия уже завершились, затем доделай её. "
    "Часть работы могла быть уже сделана (проверь текущее состояние файлов): продолжай с того места, "
    "где остановился, не переделывая готовое. Исходный запрос пользователя:\n\n{prompt}"
)

watch_lock = asyncio.Lock()
resuming: set[str] = set()  # pending tasks already handed to run_task


def import_claude_follow_up(st: dict) -> None:
    """Accept a local handoff after an automatic restart without editing the live state file."""
    path = STATE_FILE.with_name(".claude-follow-up.json")
    try:
        request = json.loads(path.read_text())
        msg, after_msg, prompt = request["msg"], request["after_msg"], request["prompt"]
        if type(msg) is not int or type(after_msg) is not int or not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("Expected message IDs and a non-empty prompt")
    except FileNotFoundError:
        return
    except (OSError, ValueError, TypeError, KeyError):
        log.exception("Could not read the Claude follow-up")
        return

    pending = st.setdefault("resume", [])
    task_id = f"claude-follow-up-{msg}"
    if not any(task["id"] == task_id for task in pending):
        pending.append({
            "id": task_id, "chat": ALLOWED_USER_ID, "msg": msg, "after_msg": after_msg,
            "prompt": prompt, "log_text": prompt, "attachments": [], "session": None,
            "model": DEFAULT_MODEL, "not_before": 0,
        })
        save_state()
    path.unlink(missing_ok=True)


def import_claude_retry(st: dict) -> None:
    """Allow one immediate attempt after the owner resets Claude's usage limit."""
    path = STATE_FILE.with_name(".claude-retry")
    try:
        task_id = path.read_text().strip()
    except FileNotFoundError:
        return
    except OSError:
        log.exception("Could not read the Claude retry request")
        return

    for task in st.get("resume", []):
        if task["id"] == task_id and waits_for(task) == "claude":
            task["retry_now"] = True
            save_state()
            break
    path.unlink(missing_ok=True)


def add_pending(
    st: dict, chat_id: int, msg_id: int, prompt: str, log_text: str, attachments: list[str],
    session: str | None, model: str, reset: datetime | None, kind: str = "",
) -> dict:
    """Remember a task cut short by a usage limit, to be finished when the limit resets."""
    not_before = reset.timestamp() + 60 if reset else time.time() + UNKNOWN_RESET_RETRY
    pending = {
        "id": uuid.uuid4().hex[:8], "chat": chat_id, "msg": msg_id, "prompt": prompt, "log_text": log_text,
        "attachments": attachments, "session": session, "model": model, "not_before": not_before,
        "kind": kind, "reset": reset.timestamp() if reset else None,
    }
    st.setdefault("resume", []).append(pending)
    if provider := provider_of(model):  # "Вместе" notes its agents' limits itself
        note_limit(st, provider, reset, kind)
    save_state()
    journal.event(f"⛔️ Лимиты: задача {msg_id} продолжится после {fmt_vn(datetime.fromtimestamp(not_before, timezone.utc))}")
    return pending


def drop_pending(st: dict, pending_id: str) -> dict | None:
    for p in st.get("resume", []):
        if p["id"] == pending_id:
            st["resume"].remove(p)
            save_state()
            return p
    return None


def schedule_watch(app: Application, at: float) -> None:
    """An extra limit check right when a limit resets, so we don't wait for the next regular one."""
    delay = at - time.time()
    if delay > 0:
        app.job_queue.run_once(limit_watch, delay)


def _usage_request() -> dict:
    token = json.loads(CREDENTIALS.read_text())["claudeAiOauth"]["accessToken"]
    req = urllib.request.Request(USAGE_URL, headers={
        "Authorization": f"Bearer {token}", "anthropic-beta": "oauth-2025-04-20", "User-Agent": "coder-bot",
    })
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


async def refresh_credentials() -> None:
    """The access token lives ~8 hours and Claude Code refreshes it when it runs; /usage costs no tokens."""
    proc = await asyncio.create_subprocess_exec(
        CLAUDE_BIN, "-p", "/usage", "--no-session-persistence", cwd=WORKDIR,
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        await asyncio.wait_for(proc.wait(), 90)
    except asyncio.TimeoutError:
        proc.kill()


# Claude's usage windows, and the models each one holds back (None: all of them)
USAGE_WINDOWS = {"five_hour": None, "seven_day": None, "seven_day_opus": "opus", "seven_day_sonnet": "sonnet"}


def blocked_windows(usage: dict, family: str) -> list[tuple[float, str]]:
    """The windows used up for this model ("opus", "sonnet", …): [(reset epoch, window)]."""
    return [(reset, kind) for kind, (used, reset) in usage.items()
            if used >= 100 and USAGE_WINDOWS.get(kind) in (None, family)]


async def fetch_usage() -> dict[str, tuple[float, float]] | None:
    """{"five_hour"/"seven_day"/"seven_day_opus"/…: (percent used, reset epoch)}, or None if it can't be read."""
    data = None
    for attempt in range(2):
        try:
            data = await asyncio.to_thread(_usage_request)
            break
        except urllib.error.HTTPError as e:
            if e.code != 401 or attempt:
                log.warning("Usage check failed: %s", e)
                return None
            await refresh_credentials()
        except Exception as e:
            log.warning("Usage check failed: %s", e)
            return None
    usage = {}
    for key in USAGE_WINDOWS:
        w = (data or {}).get(key) or {}
        try:
            usage[key] = (float(w["utilization"]), datetime.fromisoformat(w["resets_at"]).timestamp())
        except (KeyError, TypeError, ValueError):
            continue
    return usage or None


async def limit_watch(context: ContextTypes.DEFAULT_TYPE) -> None:
    if watch_lock.locked():
        return
    async with watch_lock:
        await _limit_watch(context.application)


def waits_for(p: dict) -> str | None:
    """Whose limits a task cut short waits for: "claude", "codex", or None (agy, after a restart)."""
    if p["model"] == DUO:
        return p.get("waits") or "claude"
    return provider_of(p["model"])


async def show_limits(app: Application) -> None:
    """The prompt on screen says who is out of limits for long: keep it right, quietly."""
    if not running_tasks and not any(chat_pending.values()) and chat_state(ALLOWED_USER_ID).get("prompt_msg"):
        try:
            await refresh_prompt(app.bot, ALLOWED_USER_ID)
        except TelegramError as e:
            log.info("Prompt not refreshed: %s", e)


async def limits_back(app: Application, st: dict, provider: str) -> None:
    name = PROVIDER_NAMES[provider]
    journal.event(f"✅ Лимиты {name} возобновились")
    if not any(waits_for(p) == provider for p in st.get("resume", [])):  # the tasks cut short say it when they resume
        await app.bot.send_message(ALLOWED_USER_ID, f"✅ Лимиты {name} возобновились")
        if not running_tasks and not any(chat_pending.values()):
            await send_prompt(app.bot, ALLOWED_USER_ID, silent=True)


async def check_codex(app: Application, st: dict) -> None:
    """A noted Codex limit should be over by now: ask Codex (it costs nothing) before anything is started for it."""
    until = st.get("codex_limit_until")
    if not until or until > time.time():
        return
    info = await codex_limit_info(CODEX_MODELS[DUO_HELPER][1])
    if (info.get("resetsAt") or 0) > time.time():     # not yet: there is a new reset time
        st["codex_limit_until"] = info["resetsAt"]
        st["codex_limit_kind"] = info.get("rateLimitType") or st.get("codex_limit_kind")
        save_state()
        schedule_watch(app, info["resetsAt"] + 60)
        return
    st["codex_limit_until"] = st["codex_limit_kind"] = None
    save_state()
    if info.get("checked"):            # Codex didn't answer: the next task finds out
        await limits_back(app, st, "codex")


async def _limit_watch(app: Application) -> None:
    """Limits ran out (here or anywhere else on the account) → when they reset, finish the tasks cut short
    here; if there are none, just tell the owner the limits are back. A "Вместе" waiting for an agent who turns out
    to be out for long goes on at once: the other one takes it over."""
    st = chat_state(ALLOWED_USER_ID)
    await check_codex(app, st)
    usage = None

    def due(p: dict, waits: str | None) -> bool:
        if after_msg := p.get("after_msg"):
            unfinished = (*st.get("active_by_engine", {}).values(), *st.get("resume", []))
            if any(task["msg"] == after_msg for task in unfinished):
                return False
        if p.get("interrupted") or p.get("retry_now"):
            return True
        if waits == "claude":
            family = "opus" if p["model"] == DUO else MODELS[p["model"]][1]
            # without usage data we go by the reset time Claude gave: if it's still blocked, the run fails fast
            # and is rescheduled for the new reset time
            blocked = bool(blocked_windows(usage, family)) if usage else bool(known_limit(st, "claude"))
        else:
            blocked = bool(waits and known_limit(st, waits))
        if time.time() >= p["not_before"] and not blocked:
            return True
        # the one it waits for is out for long now: the other one takes it all at once
        if p["model"] == DUO and out_for_long(st, waits) and not known_limit(st, other_agent(waits)):
            p["takeover"] = waits
            return True
        return False

    def resume_due(claude: bool) -> None:
        """claude=False: schedule work that can start before checking Claude's usage."""
        for p in list(st.get("resume", [])):
            waits = waits_for(p)
            immediate = p.get("interrupted") or p.get("retry_now")
            ours = (waits == "claude" and not immediate) == claude
            if ours and p["id"] not in resuming and due(p, waits):
                resuming.add(p["id"])
                app.create_task(resume_task(app, p))

    resume_due(claude=False)           # Codex has its own limits: Claude's don't hold its tasks
    usage = await fetch_usage()
    if usage:
        blocked = blocked_windows(usage, "opus")   # Opus: the default, and the lead of "Вместе"
        if blocked:
            until, kind = max(blocked)
            if abs((st.get("limit_until") or 0) - until) > 120 or st.get("limit_kind") != kind:
                # resets_at jitters by a second between checks
                st["limit_until"], st["limit_kind"] = until, kind
                save_state()
                schedule_watch(app, until)
                journal.event(f"⛔️ Лимиты Claude исчерпаны до {fmt_vn(datetime.fromtimestamp(until, timezone.utc))}"
                              f" ({kind_label(kind)})")
                await show_limits(app)
        elif st.get("limit_until"):
            st["limit_until"] = st["limit_kind"] = None
            save_state()
            await limits_back(app, st, "claude")
    resume_due(claude=True)


async def resume_task(app: Application, p: dict) -> None:
    try:
        notice = "После перезапуска" if p.get("interrupted") else "После сброса лимита"
        gone = p.pop("takeover", None)
        if gone:                         # a "Вместе" that waited for an agent who turns out to be out for long
            known = known_limit(chat_state(p["chat"]), gone)
            why = f"{kind_label(known[1])} до {fmt_vn(known[0])}" if known else "лимит"
            names = {"claude": MODELS[DUO_LEAD][0], "codex": MODELS[DUO_HELPER][0]}
            await app.bot.send_message(
                p["chat"], f"🔄 Задача №{p['msg']}: у {names[gone]} {why} — дальше её делает {names[other_agent(gone)]}")
        elif p.get("after_msg") and not p.get("interrupted"):
            await app.bot.send_message(p["chat"], f"▶️ Клод начал задачу №{p['msg']} после задачи №{p['after_msg']}.")
        elif not p.pop("skipped", False):  # «⏩ Без ревью» or «➡️ Передать» has said it already
            await app.bot.send_message(
                p["chat"],
                f"🔄 {notice} продолжаю задачу №{p['msg']} · {MODELS.get(p['model'], MODELS[DEFAULT_MODEL])[0]}.",
            )
        # run_task only replies to the message (no quote in a private chat), so a stub of it is enough
        message = Message(p["msg"], datetime.now(timezone.utc), Chat(p["chat"], Chat.PRIVATE))
        message.set_bot(app.bot)
        prompt = RESUME_PROMPT.format(prompt=p["prompt"]) if p["session"] else p["prompt"]
        await run_task(
            message, SimpleNamespace(bot=app.bot, application=app), prompt, sources=[],
            log_text=p["log_text"], attachments=p["attachments"], resumed=p,
        )
    except Exception:
        log.exception("Resuming a task failed")
    finally:
        resuming.discard(p["id"])


async def handle_duo_skip(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """«⏩ Без ревью» / «⏩ Без Opus max»: a "Вместе" waiting for an agent's limit goes on now without it: the lead
    finishes without the review, or Codex takes the task over from Claude."""
    query = update.callback_query
    if reject(update):
        return
    st = chat_state(query.message.chat.id)
    pending_id, _, agent = query.data.partition(":")[2].partition(":")
    agent = agent if agent in LIMIT_STATE else "codex"   # the buttons of before 23.11.2026 skip Codex's review
    p = next((p for p in st.get("resume", []) if p["id"] == pending_id and p.get("duo")), None)
    if not p or p["id"] in resuming:
        await query.answer("Задача уже не ждёт")
        return
    review = p["duo"].get("step") == "review"
    p["duo"]["skip"] = agent
    p.update(not_before=0, waits="", skipped=True)
    save_state()
    other = MODELS[DUO_LEAD if agent == "codex" else DUO_HELPER][0]
    done = "⏩ Доделываю без ревью" if review else f"⏩ Продолжает {other}"
    try:
        await query.edit_message_text(query.message.text + f"\n\n{done}", reply_markup=None)
    except BadRequest:
        pass
    await query.answer()
    journal.event(f"🔘 Задача {p['msg']}: " + ("без ревью" if review else f"продолжает {other}"))
    resuming.add(p["id"])
    context.application.create_task(resume_task(context.application, p))


HANDOVER_PROMPT = (
    "[Эту задачу начал {who}, но у него закончился {kind}{until}. Доделай её ты. Часть работы могла быть уже "
    "сделана: проверь текущее состояние файлов и продолжай, не переделывая готовое.{log}{no_net}]\n\n"
    "Что {who} менял и запускал (по журналу инструментов; правки через команды видны только в командах):\n{work}\n\n"
    "{said}Запрос пользователя:\n{prompt}"
)


def handover_prompt(p: dict, target: str) -> str:
    """For the agent that takes over a task: what the first one did, and where its conversation is."""
    path = transcript(provider_of(p["model"]) or "claude", p.get("session"))
    return HANDOVER_PROMPT.format(
        who=MODELS.get(p["model"], MODELS[DEFAULT_MODEL])[0], kind=kind_label(p.get("kind") or ""),
        until=f" до {fmt_vn(datetime.fromtimestamp(p['reset'], timezone.utc))}" if p.get("reset") else "",
        log=f" Ход его работы — в файле {path} (JSONL, читай с конца), если понадобится." if path else "",
        no_net=DUO_NO_NET if target in CODEX_MODELS else "", work=p.get("work") or "(ничего)",
        said=f"Его последний ответ:\n{p['said']}\n\n" if p.get("said") else "", prompt=p["prompt"],
    )


async def handle_handover(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """«➡️ Передать …»: a task waiting for its agent's long limit (days, maybe) goes to the other agent now."""
    query = update.callback_query
    if reject(update):
        return
    st = chat_state(query.message.chat.id)
    p = next((p for p in st.get("resume", []) if p["id"] == query.data.partition(":")[2] and p.get("handover")), None)
    if not p or p["id"] in resuming:
        await query.answer("Задача уже не ждёт")
        return
    target = p.pop("handover")
    p.update(prompt=handover_prompt(p, target), session=None, model=target, not_before=0, skipped=True,
             **{"from": p["model"]})
    save_state()
    name = MODELS[target][0]
    try:
        await query.edit_message_text(query.message.text + f"\n\n➡️ Передано {name}", reply_markup=None)
    except BadRequest:
        pass
    await query.answer()
    journal.event(f"🔘 Задача {p['msg']} передана {name}")
    resuming.add(p["id"])
    context.application.create_task(resume_task(context.application, p))


async def handle_resume_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if reject(update):
        return
    dropped = drop_pending(chat_state(query.message.chat.id), query.data.partition(":")[2])
    try:
        await query.edit_message_text(
            query.message.text + ("\n\n✖️ Автопродолжение отменено" if dropped else ""), reply_markup=None
        )
    except BadRequest:
        pass
    await query.answer("Автопродолжение отменено" if dropped else "Задача уже не ждёт продолжения")
    if dropped:
        journal.event(f"🔘 Автопродолжение задачи {dropped['msg']} отменено")


# ---------- memory: what can wait while two agents work ----------

# Two agents at once barely fit in this server's memory (909 MB; a Claude process takes ~230 MB). For that time the
# owner lets stop what can wait (21.11.2026): the GitHub PR monitoring and the other bots. The payouts watch
# (gonka-bounty-watch) and the Bitfury watch always run.
SPARE_UNITS = ["gonka-pr-watch.timer", "gonka-pr-explain.timer", "gonka-playbook-update.timer",
               "anki-bot.service", "iq-bot.service", "philo-bot.service", "faces-bot.service"]
SPARE_AT = 2                           # agent tasks running at once
SPARE_NAMES = {"gonka-pr-watch.timer": "мониторинг PR", "gonka-pr-explain.timer": "мониторинг PR",
               "gonka-playbook-update.timer": "обновление выжимки по Gonka", "anki-bot.service": "бот anki",
               "iq-bot.service": "бот iq", "philo-bot.service": "бот philo", "faces-bot.service": "бот faces"}


def spare_note(units: list[str]) -> str:
    """What is stopped, by name: the other bots are off anyway since 24.11.2026, so it is mostly the PR watch."""
    return "⏸ Пока работают два агента, на паузе: " + ", ".join(dict.fromkeys(SPARE_NAMES.get(u, u) for u in units))
spare_lock = asyncio.Lock()
spare_jobs: set = set()


async def systemctl(*args: str) -> bool:
    proc = await asyncio.create_subprocess_exec(
        "sudo", "-n", "systemctl", *args,
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, err = await asyncio.wait_for(proc.communicate(), 90)
    except asyncio.TimeoutError:
        proc.kill()
        log.warning("systemctl %s: timed out", " ".join(args))
        return False
    if proc.returncode:
        log.warning("systemctl %s: %s", " ".join(args), err.decode(errors="replace").strip()[:300])
    return proc.returncode == 0


async def unit_active(unit: str) -> bool:
    proc = await asyncio.create_subprocess_exec(
        "systemctl", "is-active", "--quiet", unit,
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    return await proc.wait() == 0


async def spare_memory(bot) -> None:
    """Two agents at once: stop what can wait. Fewer: start it again. Called whenever a task starts or ends."""
    async with spare_lock:
        st = chat_state(ALLOWED_USER_ID)
        paused = st.get("paused_units") or []
        busy = len(active_runs) >= SPARE_AT and not shutting_down
        if busy and not paused:
            units = [u for u in SPARE_UNITS if await unit_active(u)]
            if not units:
                return
            st["paused_units"] = units  # noted first: if the bot dies meanwhile, its start brings them back
            save_state()
            await systemctl("stop", *units)
            journal.event("⏸ Два агента сразу, остановлены: " + ", ".join(units))
            try:
                note = await bot.send_message(ALLOWED_USER_ID, spare_note(units), disable_notification=True)
                st["paused_msg"] = note.message_id
                save_state()
                await bring_down(bot, note.message_id)   # the tasks' buttons stay at the bottom
            except TelegramError as e:
                log.warning("Could not say what was stopped: %s", e)
        elif not busy and paused:
            if not await systemctl("start", *paused):
                return                 # tried again at the next task's end, or at the bot's start
            st["paused_units"] = []
            msg_id = st.pop("paused_msg", None)
            save_state()
            journal.event("▶️ Снова работают: " + ", ".join(paused))
            if msg_id:
                try:
                    await bot.delete_message(ALLOWED_USER_ID, msg_id)
                except TelegramError:
                    pass


def spare_soon(bot) -> None:
    """In the background: the task doesn't wait for systemctl."""
    job = asyncio.create_task(spare_memory(bot))
    spare_jobs.add(job)
    job.add_done_callback(spare_jobs.discard)


# ---------- self-restart on code change ----------

async def maybe_restart(app: Application) -> bool:
    """Restart if the bot's code changed. Returns True if a restart was triggered."""
    global STARTUP_FINGERPRINT
    if running_tasks or code_fingerprint() == STARTUP_FINGERPRINT:
        return False
    try:
        for path in BOT_DIR.glob("*.py"):
            py_compile.compile(str(path), doraise=True)
    except py_compile.PyCompileError as e:
        log.error("New code does not compile, not restarting: %s", e)
        await app.bot.send_message(
            ALLOWED_USER_ID, f"⚠️ Код бота изменён, но содержит ошибку — перезапуск отменён:\n{e.msg[:3000]}"
        )
        STARTUP_FINGERPRINT = code_fingerprint()  # don't spam until it changes again
        return False
    log.info("Bot code changed, restarting")
    for chat, st in state.items():
        await delete_prompt(app.bot, int(chat))
        msg = await app.bot.send_message(int(chat), "🔄 Код бота обновлён — перезапускаюсь…")
        st["restart_msg"] = msg.message_id
    save_state()
    # systemd (Restart=always) brings the bot back with the new code
    os.kill(os.getpid(), 15)
    return True


last_error_notice = 0.0
NET_OUTAGE_NOTICE = 10 * 60  # tell the owner about a lost connection only if it lasted at least this long
net_errors: list[float] = []  # [first, last] time of the current run of network errors


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Log every unhandled error; tell the owner (at most once a minute) and bring the prompt back.
    Network glitches (polling retries by itself) only go to the logs, see report_outage."""
    global last_error_notice
    if isinstance(context.error, NetworkError) and not isinstance(context.error, BadRequest):
        log.warning("Network error: %s", context.error)
        now = time.monotonic()
        net_errors[:] = [net_errors[0] if net_errors else now, now]
        return
    log.error("Unhandled error", exc_info=context.error)
    journal.event(f"⚠️ Ошибка в боте: {type(context.error).__name__}: {context.error}")
    if isinstance(update, Update) and not is_allowed(update):
        return  # strangers get nothing
    if time.monotonic() - last_error_notice < 60:
        return
    last_error_notice = time.monotonic()
    try:
        await context.bot.send_message(
            ALLOWED_USER_ID, f"⚠️ Ошибка в боте: {type(context.error).__name__}: {str(context.error)[:500]}"
        )
        if not running_tasks:
            await send_prompt(context.bot, ALLOWED_USER_ID)
    except TelegramError:
        log.exception("Could not report the error")


async def report_outage(bot) -> None:
    """A minute without network errors means the connection is back; report it if it was down for long."""
    if not net_errors or time.monotonic() - net_errors[1] < 60:
        return
    first, last = net_errors
    net_errors.clear()
    if last - first >= NET_OUTAGE_NOTICE:
        journal.event(f"⚠️ Связь с Telegram пропадала на {fmt_duration(last - first)}")
        try:
            await bot.send_message(ALLOWED_USER_ID, f"⚠️ Связь с Telegram пропадала на {fmt_duration(last - first)}")
        except TelegramError:
            log.exception("Could not report the outage")


async def drop_expired_models(context: ContextTypes.DEFAULT_TYPE) -> None:
    """A model's last day is over: take its buttons off the prompt that is on screen (quietly, by an edit)."""
    for chat, st in list(state.items()):
        if st.get("prompt_msg"):
            try:
                await refresh_prompt(context.bot, int(chat))
            except TelegramError as e:
                log.warning("Could not refresh the prompt in %s: %s", chat, e)


def schedule_model_expiry(app: Application) -> None:
    for until in sorted(set(MODEL_UNTIL.values())):
        end = datetime(until.year, until.month, until.day, tzinfo=VN_TZ) + timedelta(days=1, seconds=5)
        if end > datetime.now(VN_TZ):
            app.job_queue.run_once(drop_expired_models, end.astimezone(timezone.utc))


async def periodic_check(context: ContextTypes.DEFAULT_TYPE) -> None:
    await report_outage(context.bot)
    if not any(chat_pending.values()):  # never restart between queued tasks
        await maybe_restart(context.application)


async def on_startup(app: Application) -> None:
    def stop_for_signal():
        global shutting_down
        shutting_down = True
        app.stop_running()

    if isinstance(app, Application):
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGABRT):
            asyncio.get_running_loop().add_signal_handler(sig, stop_for_signal)
    for st in state.values():
        checkpoints = list(st.pop("active_by_engine", {}).values())
        if legacy := st.pop("active", None):
            checkpoints.append(legacy)
        for pending in checkpoints:
            pending.update(not_before=0, interrupted=True)
            st.setdefault("resume", []).append(pending)
        for task in st.get("resume", []):
            if task["not_before"] > time.time():
                schedule_watch(app, task["not_before"])
    import_claude_follow_up(chat_state(ALLOWED_USER_ID))
    import_claude_retry(chat_state(ALLOWED_USER_ID))
    save_state()
    await spare_memory(app.bot)        # stopped for two agents before a crash or a restart: back they go
    journal.cleanup()
    journal.event("▶️ Бот запущен")
    # Commands are visible only in the owner's chat; everyone else sees no menu.
    await app.bot.delete_my_commands()
    await app.bot.set_my_commands(
        [*(BotCommand(key, MODES[key]) for key in MODES), BotCommand("btw", "Короткий вопрос, задача не прервётся")],
        scope=BotCommandScopeChat(ALLOWED_USER_ID),
    )
    for chat, st in list(state.items()):
        chat_id = int(chat)
        try:
            restart_msg = st.pop("restart_msg", None)
            if restart_msg is not None:
                try:
                    await app.bot.delete_message(chat_id, restart_msg)
                except TelegramError:
                    pass
                await app.bot.send_message(chat_id, "✅ Бот перезапущен с новым кодом")
            await refresh_prompt(app.bot, chat_id)
        except TelegramError as e:
            log.warning("Startup message to %s failed: %s", chat_id, e)
    save_state()


def main() -> None:
    if not TOKEN:
        sys.exit(f"TELEGRAM_BOT_TOKEN is not set (put it in {BOT_DIR / '.env'})")
    app = Application.builder().token(TOKEN).concurrent_updates(True).post_init(on_startup).build()
    app.add_handler(CommandHandler("start", handle_start))
    app.add_handler(CommandHandler(list(MODES), handle_mode_command))
    app.add_handler(CommandHandler("btw", handle_btw))
    app.add_handler(CallbackQueryHandler(handle_button, pattern=r"^(mode|model):"))
    app.add_handler(CallbackQueryHandler(handle_run_button, pattern=r"^run:"))
    app.add_handler(CallbackQueryHandler(handle_resume_cancel, pattern=r"^resume_cancel:"))
    app.add_handler(CallbackQueryHandler(handle_duo_skip, pattern=r"^duo_skip:"))
    app.add_handler(CallbackQueryHandler(handle_handover, pattern=r"^handover:"))
    app.add_handler(MessageHandler(filters.UpdateType.MESSAGE & filters.TEXT & ~filters.COMMAND, handle_message))
    app.add_handler(MessageHandler(filters.UpdateType.MESSAGE & (filters.PHOTO | filters.Document.ALL), handle_attachment))
    app.add_handler(MessageHandler(filters.UpdateType.MESSAGE & (filters.VOICE | filters.AUDIO), handle_voice))
    app.add_error_handler(on_error)
    app.job_queue.run_repeating(periodic_check, interval=30, first=30)
    app.job_queue.run_repeating(limit_watch, interval=WATCH_INTERVAL, first=20)
    app.job_queue.run_repeating(bump_watch, interval=BUMP_INTERVAL, first=BUMP_INTERVAL)
    schedule_model_expiry(app)
    log.info("Bot started, allowed user id: %s, workdir: %s", ALLOWED_USER_ID, WORKDIR)
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
