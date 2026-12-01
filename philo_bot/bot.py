#!/usr/bin/env python3
"""A chat with great people: one bot, many agents, a chat of its own for every user.

Every participant is a process of its own (agent.py) with its own instructions and memory. It reads the chat
and decides for itself when to write, so there is no queue and no moderator here: the bot starts the processes,
brings every message to all of them and prints what they write under their names. Text comes from Gonka.

Every user has a chat of their own: their own people and their own processes, so two users who both call Sartre
talk to two different agents. A newcomer is welcomed with a menu: five people to start with, and three more names
after each pick (personas.CATALOG). The bot is private: the owner from .env, guests by a one-time link (/invite).
"""

import asyncio
import contextlib
import contextvars
import hashlib
import html
import json
import logging
import os
import py_compile
import re
import secrets
import sys
import time
from collections import deque
from pathlib import Path

import httpx
from telegram import BotCommand, BotCommandScopeChat, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest, NetworkError, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from telegram.request import HTTPXRequest

import activity_log
from personas import (BUILTIN, CATALOG, KANT, PERSONA_MAKER, START, check_prompt, mentions, norm, parse_persona,
                      refresh, save_written)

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
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0"))
# Every message costs Gonka tokens, so the bot is private: these numeric IDs and the guests they invite.
# Empty = open to everyone.
ALLOWED_IDS = {int(x) for x in os.environ.get("ALLOWED_USER_IDS", "").replace(" ", "").split(",") if x}
PUBLIC = not ALLOWED_IDS

import gonka  # noqa: E402  (takes its settings from the environment loaded above)

RATE_LIMIT = (20, 10.0)    # at most 20 updates per 10 seconds per user
TG_LIMIT = 4000
MAX_INPUT = 3000           # characters of a user message that reach the agents
HISTORY_KEEP = 200         # messages stored
AGENT_MEMORY = 40          # messages a new agent process gets
MAX_PEOPLE = 8             # a process each, about 20 MB of memory
MENU_SIZE = 30             # names in the menu; the oldest suggestions nobody took make room for new ones
RESPAWN_PAUSE = 30         # seconds before a crashed agent comes back
PIPE_LIMIT = 1 << 22
INVITE_DAYS = 7

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("bot")

running_tasks = 0


def journal(text: str) -> None:
    try:
        activity_log.event(text)
    except OSError:
        log.exception("Journal write failed")


# ---------- state ----------

STATE_FILE = BOT_DIR / ".state.json"
try:
    state: dict[str, dict] = json.loads(STATE_FILE.read_text())
    for st in state.values():          # written before messages had a time
        for entry in st.get("log", []):
            entry.setdefault("ts", int(STATE_FILE.stat().st_mtime))
except (OSError, ValueError):
    state = {}


def save_state() -> None:
    # write-then-rename: a crash mid-write can't leave a truncated state file
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1, ensure_ascii=False))
    tmp.chmod(0o600)
    tmp.replace(STATE_FILE)


def chat_state(chat_id: int) -> dict:
    st = state.setdefault(str(chat_id), {})
    st.setdefault("participants", [])  # a newcomer picks them in the menu
    st.setdefault("custom", {})        # personas written for this chat stay here after they are removed
    st.setdefault("log", [])           # {"k": "u"|"p"|"n", "id": persona, "name": str, "t": text, "ts": seconds}
    st.setdefault("auto", True)        # they may break a long silence on their own
    st.setdefault("welcome", not st["participants"] and not st["log"])   # nobody called yet: the menu says hello
    st.setdefault("menu_msg", None)
    st.setdefault("picked", None)      # who is ticked in the open menu, None when there is no menu
    st.setdefault("recs", [])          # names in the menu: catalog ids, custom ids, "+Имя" for somebody not written yet
    st.setdefault("awaiting_add", False)
    st.setdefault("ask_msg", None)     # «Кого позвать?» while a name is awaited
    st.setdefault("user", "Собеседник")
    st["participants"] = [p for p in st["participants"] if persona_of(st, p)]
    return st


def persona_of(st: dict, pid: str) -> dict | None:
    """A persona ready to join a chat: from the catalog with its prompt written, or written for this chat."""
    return BUILTIN.get(pid) or st["custom"].get(pid)


def add_log(st: dict, kind: str, name: str, text: str, pid: str | None = None) -> dict:
    entry = {"k": kind, "id": pid, "name": name, "t": text, "ts": int(time.time())}
    st["log"].append(entry)
    del st["log"][:-HISTORY_KEEP]
    return entry


def jot(chat_id: int, text: str) -> None:
    """The journal line of a chat: a guest's chat is marked with the guest's name."""
    journal(text if chat_id == ADMIN_ID else f"[{chat_state(chat_id)['user']}] {text}")


def merge_duplicates(st: dict) -> None:
    """A persona written for this chat before the catalog had the same person becomes the catalog one."""
    for cid, persona in list(st["custom"].items()):
        pid = next((p for p, meta in BUILTIN.items()
                    if norm(meta["short"]) == norm(persona["short"]) or norm(meta["full"]) == norm(persona["full"])), None)
        if pid is None:
            continue
        rename = lambda x: pid if x == cid else x
        st["participants"] = list(dict.fromkeys(map(rename, st["participants"])))
        st["recs"] = list(dict.fromkeys(map(rename, st["recs"])))
        if st["picked"] is not None:
            st["picked"] = list(dict.fromkeys(map(rename, st["picked"])))
        for entry in st["log"]:
            if entry.get("id") == cid:
                entry["id"] = pid
        del st["custom"][cid]
        log.info("Persona %s is now %s", cid, pid)


# ---------- access: the owner from .env, guests by a one-time link ----------

ACCESS_FILE = BOT_DIR / ".access.json"


def load_access() -> dict:
    try:
        data = json.loads(ACCESS_FILE.read_text())
    except (OSError, ValueError):
        data = {}
    data.setdefault("users", {})       # guests: user id → {"name": first name, "ts": when they came}
    data.setdefault("invites", {})     # codes of links nobody has used yet → when made
    return data


access = load_access()


def save_access() -> None:
    tmp = ACCESS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(access, indent=1, ensure_ascii=False))
    tmp.chmod(0o600)
    tmp.replace(ACCESS_FILE)


def allowed(user_id: int) -> bool:
    return PUBLIC or user_id in ALLOWED_IDS or str(user_id) in access["users"]


def make_invite() -> str:
    now = time.time()
    for code, made in list(access["invites"].items()):
        if now - made > INVITE_DAYS * 86400:
            del access["invites"][code]
    code = secrets.token_urlsafe(9)
    access["invites"][code] = int(now)
    save_access()
    return code


def use_invite(code: str, user) -> bool:
    made = access["invites"].get(code)
    if made is None or time.time() - made > INVITE_DAYS * 86400:
        return False
    del access["invites"][code]
    access["users"][str(user.id)] = {"name": (user.first_name or "Гость")[:40], "ts": int(time.time())}
    save_access()
    return True


# ---------- names ----------

def find_persona(st: dict, query: str) -> str | None:
    """Whom a name means: a catalog id (written or not yet) or a persona of this chat."""
    everybody = [*CATALOG.items(), *st["custom"].items()]
    q = norm(query).strip()
    for pid, persona in everybody:
        if q in (norm(persona["short"]), norm(persona["full"])):
            return pid
    for pid, persona in everybody:
        if mentions(persona, query):
            return pid
    return None


def split_names(text: str) -> list[str]:
    parts = re.split(r",|;|\n|\s+и\s+", text)
    return [p.strip(" .!?\"«»") for p in parts if p.strip(" .!?\"«»")]


# Plain phrases work like commands; whatever turns out not to be a person goes to the agents as a message.
ADD_RE = re.compile(r"^(?:добавь|добавить|позови|позвать|пригласи|зови|подключи)\s+(?:в чат\s+|сюда\s+|ещё\s+|еще\s+)*(.{2,80})$", re.I)
REMOVE_RE = re.compile(r"^(?:убери|убрать|удали|удалить|выгони|исключи)\s+(?:из чата\s+|отсюда\s+)*(.{2,80})$", re.I)
# What a newcomer may write before anybody is called; it is not a name.
NOT_NAMES = {"привет", "приветик", "здравствуй", "здравствуйте", "хай", "ку", "hello", "hi", "start", "старт",
             "начать", "ок", "окей", "да", "нет", "спасибо", "помощь", "help", "меню", "добрый", "день", "вечер", "утро"}


def looks_like_names(st: dict, text: str) -> bool:
    """A newcomer answering «Кого позовём?» by writing names instead of tapping them."""
    parts = split_names(text)
    if "?" in text or not parts:
        return False
    for part in parts:
        words = re.findall(r"[a-zа-я]+", norm(part))
        if not find_persona(st, part) and (not 0 < len(words) <= 3 or set(words) & NOT_NAMES):
            return False
    return True


# ---------- new personas ----------

async def make_persona(name: str) -> dict | None:
    messages = [{"role": "system", "content": PERSONA_MAKER.format(example=KANT)},
                {"role": "user", "content": f"Кого добавить: {name}"}]
    return await gonka.ask(messages, parse_persona, max_tokens=8000, timeout=240)  # takes a minute or two


writing: dict[str, asyncio.Task] = {}      # catalog prompts being written: one for all the chats that want it


async def write_catalog(pid: str) -> None:
    messages = [{"role": "system", "content": PERSONA_MAKER.format(example=KANT)},
                {"role": "user", "content": f"Кого добавить: {CATALOG[pid]['full']}"}]
    prompt = await gonka.ask(messages, lambda text: check_prompt((parse_persona(text) or {}).get("prompt", "")),
                             max_tokens=8000, timeout=240)
    save_written(pid, prompt)
    journal(f"📝 Написан {CATALOG[pid]['full']}")


async def catalog_prompt(pid: str) -> None:
    """Somebody from the catalog whose prompt was not written in advance: the model writes it once for everybody."""
    task = writing.get(pid)
    if task is None:
        task = writing[pid] = asyncio.create_task(write_catalog(pid))
        task.add_done_callback(lambda _: writing.pop(pid, None))
    await asyncio.shield(task)


def new_custom_id(st: dict) -> str:
    n = 1
    while f"c{n}" in st["custom"]:
        n += 1
    return f"c{n}"


def keep_custom(st: dict, persona: dict) -> str:
    """A persona the model wrote for this chat. "Нитше" and "Ницше" are one person."""
    pid = find_persona(st, persona["full"])
    if pid and persona_of(st, pid):
        return pid
    pid = new_custom_id(st)
    st["custom"][pid] = persona
    save_state()
    return pid


async def ready_persona(st: dict, item: str) -> str | None:
    """The id of a ready persona for a catalog id, a custom id or "+Имя"; None if the model says it is nobody."""
    if item in CATALOG:
        if item not in BUILTIN:
            await catalog_prompt(item)
        return item
    if item in st["custom"]:
        return item
    persona = await make_persona(item[1:])
    return keep_custom(st, persona) if persona else None


# ---------- Telegram helpers ----------

_retry = contextvars.ContextVar("retry", default="safe")


@contextlib.contextmanager
def retry_mode(mode: str):
    """"always" — repeat sends too (a rare duplicate is better than a message lost after a model call)."""
    token = _retry.set(mode)
    try:
        yield
    finally:
        _retry.reset(token)


class TgRequest(HTTPXRequest):
    """Repeats a failed Bot API call: edits, deletions and get/set after any network error, a send only if
    it surely did not reach Telegram (unless retry_mode("always"))."""
    PAUSES = (0.5, 2.0)
    REPEATABLE = ("edit", "delete", "get", "set")
    NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)

    async def do_request(self, url: str, method: str, *args, **kwargs):
        name = url.rsplit("/", 1)[-1]          # the API method (the URL itself contains the token)
        for pause in (*self.PAUSES, None):
            try:
                return await super().do_request(url, method, *args, **kwargs)
            except NetworkError as e:          # transport errors only: BadRequest etc. come later
                mode = _retry.get()
                safe = name.startswith(self.REPEATABLE) or isinstance(e.__cause__, self.NOT_SENT)
                if pause is None or mode == "off" or (mode == "safe" and not safe):
                    raise
                log.warning("%s: %s, retrying in %.1f s", name, e, pause)
                await asyncio.sleep(pause)


async def ack(query, text: str | None = None) -> None:
    try:
        await query.answer(text)
    except TelegramError as e:
        log.info("callback answer: %s", e)


def is_allowed(update: Update) -> bool:
    """Private chats only; in a private bot — only the owner and the guests."""
    user, chat = update.effective_user, update.effective_chat
    if not (user and chat and chat.type == "private" and chat.id == user.id):
        return False
    return allowed(user.id)


recent: dict[int, deque] = {}


def rate_limited(user_id: int) -> bool:
    limit, window = RATE_LIMIT
    q = recent.setdefault(user_id, deque())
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


async def keep_typing(bot, chat_id: int, stop: asyncio.Event) -> None:
    """Show "typing…" in the chat header until `stop` is set (one chat action lasts ~5 s)."""
    while not stop.is_set():
        try:
            await bot.send_chat_action(chat_id, ChatAction.TYPING)
        except TelegramError:
            pass
        try:
            await asyncio.wait_for(stop.wait(), timeout=4)
        except asyncio.TimeoutError:
            pass


async def delete_message(bot, chat_id: int, msg_id: int | None) -> None:
    if msg_id:
        try:
            await bot.delete_message(chat_id, msg_id)
        except TelegramError:
            pass


def format_message(persona: dict, text: str) -> str:
    return f"{persona['emoji']} <b>{html.escape(persona['full'])}</b>\n{html.escape(text)}"


async def say(bot, chat_id: int, text: str, silent: bool = False) -> None:
    with retry_mode("always"):
        await bot.send_message(chat_id, text, parse_mode=ParseMode.HTML, disable_notification=silent)


# ---------- the agents: a process each ----------

class Room:
    """One chat: the agent processes and the wires between them. It never decides who speaks."""

    def __init__(self, bot, chat_id: int) -> None:
        self.bot, self.chat_id = bot, chat_id
        self.agents: dict[str, asyncio.subprocess.Process] = {}
        self.spawning = asyncio.Lock()
        self.publishing = asyncio.Lock()   # one message at a time: the log, the chat and the agents agree on the order
        self.typing: set[str] = set()      # agents at work that the user should know about
        self.stop_typing: asyncio.Event | None = None
        self.failed: set[str] = set()      # agents that could not get through to Gonka
        self.apologized: dict | None = None    # the user message the notice was about


rooms: dict[int, Room] = {}
background: set[asyncio.Task] = set()


def room_of(bot, chat_id: int) -> Room:
    return rooms.setdefault(chat_id, Room(bot, chat_id))


def in_background(work) -> None:
    task = asyncio.create_task(work)
    background.add(task)
    task.add_done_callback(background.discard)


def send(proc: asyncio.subprocess.Process, event: dict) -> None:
    if not proc.stdin.is_closing():
        proc.stdin.write(json.dumps(event, ensure_ascii=False).encode() + b"\n")


def broadcast(room: Room, event: dict) -> None:
    for proc in room.agents.values():
        send(proc, event)


def shorts(st: dict) -> list[str]:
    return [persona_of(st, p)["short"] for p in st["participants"]]


def people_event(st: dict) -> dict:
    """Who is in the chat and how each of them may be called («Достоевского», «Марка Аврелия»)."""
    return {"type": "people", "people": shorts(st),
            "names": {persona_of(st, p)["short"]: persona_of(st, p)["aliases"] for p in st["participants"]}}


def set_typing(room: Room, pid: str, on: bool) -> None:
    (room.typing.add if on else room.typing.discard)(pid)
    if room.typing and room.stop_typing is None:
        room.stop_typing = asyncio.Event()
        in_background(keep_typing(room.bot, room.chat_id, room.stop_typing))
    elif not room.typing and room.stop_typing is not None:
        room.stop_typing.set()
        room.stop_typing = None


async def spawn(room: Room, pid: str, joined: bool) -> None:
    # the agent talks to Gonka only, the Telegram token is none of its business
    env = {k: v for k, v in os.environ.items() if k != "TELEGRAM_BOT_TOKEN"}
    proc = await asyncio.create_subprocess_exec(
        sys.executable, str(BOT_DIR / "agent.py"), env=env, limit=PIPE_LIMIT,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
    st = chat_state(room.chat_id)
    people = people_event(st)
    send(proc, {"type": "hello", "id": pid, "persona": persona_of(st, pid), "people": people["people"],
                "names": people["names"], "user": st["user"], "auto": st["auto"], "joined": joined,
                "log": st["log"][-AGENT_MEMORY:]})
    room.agents[pid] = proc            # no await since the snapshot above: it can't miss a message
    in_background(listen(room, pid, proc))
    log.info("Agent %s in chat %s: process %d", pid, room.chat_id, proc.pid)


def stop_agent(room: Room, pid: str) -> None:
    proc = room.agents.pop(pid)
    set_typing(room, pid, False)
    with contextlib.suppress(ProcessLookupError):
        proc.terminate()


async def sync_agents(room: Room, joined: tuple[str, ...] = ()) -> None:
    """Every participant has a live process, and nobody else does."""
    st = chat_state(room.chat_id)
    async with room.spawning:
        for pid in [p for p in room.agents if p not in st["participants"]]:
            stop_agent(room, pid)
        for pid in st["participants"]:
            if pid not in room.agents:
                await spawn(room, pid, pid in joined)


async def listen(room: Room, pid: str, proc: asyncio.subprocess.Process) -> None:
    while line := await proc.stdout.readline():
        try:
            await on_agent(room, pid, json.loads(line))
        except Exception:
            log.exception("Agent %s: bad event", pid)
    await proc.wait()
    if room.agents.get(pid) is not proc:
        return                         # stopped on purpose
    del room.agents[pid]
    set_typing(room, pid, False)
    log.error("Agent %s died: exit code %s", pid, proc.returncode)
    jot(room.chat_id, f"❌ Агент {pid} упал, код {proc.returncode}")
    await asyncio.sleep(RESPAWN_PAUSE)
    await sync_agents(room)


async def on_agent(room: Room, pid: str, event: dict) -> None:
    st = chat_state(room.chat_id)
    persona = persona_of(st, pid)
    kind = event["type"]
    if kind == "say":
        await publish(room, pid, event)
    elif kind == "typing":
        set_typing(room, pid, event["on"])
    elif kind == "thought":
        jot(room.chat_id, f"💭 {persona['short']} {event['text']}")
    elif kind == "error":
        await gonka_failed(room, pid, event["text"])


async def publish(room: Room, pid: str, event: dict) -> None:
    """An agent decided to write. Only what really got into the chat reaches the others."""
    st = chat_state(room.chat_id)
    persona = persona_of(st, pid)
    async with room.publishing:
        if pid not in st["participants"]:      # removed while typing
            return
        # only the first answer to the user may buzz, and only if it is an answer
        silent = bool(event.get("opener")) or not st["log"] or st["log"][-1]["k"] == "p"
        entry = add_log(st, "p", persona["short"], event["text"], pid)
        if event.get("opener"):
            entry["o"] = 1             # a new stretch of talk nobody asked for
        save_state()
        jot(room.chat_id, f"{persona['emoji']} {persona['short']}: {event['text']}")
        try:
            await say(room.bot, room.chat_id, format_message(persona, event["text"]), silent)
        except TelegramError as e:
            log.warning("Message not delivered: %s", e)
            st["log"].remove(entry)    # the agents must not remember what nobody saw
            save_state()
            if proc := room.agents.get(pid):
                send(proc, {"type": "undelivered"})
            return
        room.failed.clear()
        broadcast(room, {"type": "entry", "entry": entry})


async def gonka_failed(room: Room, pid: str, text: str) -> None:
    """Somebody couldn't think. That is the user's concern only if the user is left with no answer at all."""
    log.error("Gonka: %s", text)
    jot(room.chat_id, f"❌ Гонка: {text}")
    st = chat_state(room.chat_id)
    room.failed.add(pid)
    last = st["log"][-1] if st["log"] else None
    if last and last["k"] == "u" and last is not room.apologized and room.failed >= set(room.agents):
        room.apologized = last
        await say(room.bot, room.chat_id, "⚠️ Гонка не отвечает, напиши ещё раз")


async def tell_everyone(room: Room, entry: dict) -> None:
    await sync_agents(room)
    broadcast(room, {"type": "entry", "entry": entry})


# ---------- the menu: who is in the chat and whom to call, with suggestions ----------

WELCOME = ("👋 Привет, {name}! Здесь ты переписываешься с великими людьми: они спорят с тобой и между собой, "
           "каждый со своим характером.")
preparing: dict[int, set[str]] = {}    # chat → names in its menu the model is writing right now


def is_ready(st: dict, item: str) -> bool:
    return item in BUILTIN or item in st["custom"]


def related_of(st: dict, pid: str) -> list[str]:
    """Whom to suggest to somebody who picked `pid`."""
    if pid in CATALOG:
        return list(CATALOG[pid]["related"])
    found = []
    for name in (st["custom"].get(pid) or {}).get("related", []):
        key = find_persona(st, name) or f"+{name}"
        if key != pid:
            found.append(key)
    return found


def suggest(st: dict, pid: str) -> None:
    """Somebody was picked: the people they bring to mind appear right after them in the menu."""
    recs = st["recs"]
    if pid not in recs:
        recs.insert(0, pid)
    at = recs.index(pid) + 1
    for other in related_of(st, pid):
        if other not in recs:
            recs.insert(at, other)
            at += 1


def first_recs(st: dict) -> list[str]:
    return list(dict.fromkeys([*START, *(r for p in st["participants"] for r in related_of(st, p))]))


def valid_item(st: dict, item: str) -> bool:
    return item.startswith("+") or item in CATALOG or item in st["custom"]


def menu_items(chat_id: int, st: dict) -> list[str]:
    picked = st["picked"] or []
    items = [i for i in dict.fromkeys([*(p for p in [*st["participants"], *picked] if p not in st["recs"]), *st["recs"]])
             if valid_item(st, i)]
    keep = {*st["participants"], *picked, *preparing.get(chat_id, ())}
    extra = len(items) - MENU_SIZE
    if extra > 0:
        drop = set([i for i in items if i not in keep][:extra])
        items = [i for i in items if i not in drop]
    return items


def item_label(st: dict, item: str) -> tuple[str, str]:
    """Emoji and name of a menu item."""
    if item.startswith("+"):
        name = item[1:]
        return "👤", name if len(name) <= 14 else name.split()[-1]
    persona = persona_of(st, item) or CATALOG[item]
    return persona["emoji"], persona["short"]


def item_key(item: str) -> str:
    """callback_data is 64 bytes: a name not written yet goes by a hash."""
    return "n" + hashlib.sha1(item.encode()).hexdigest()[:10] if item.startswith("+") else item


def people_line(st: dict, pids: list[str]) -> str:
    return " · ".join(" ".join(item_label(st, p)) for p in pids)


def fits(row: list[str]) -> bool:
    """Buttons of a row share its width: about 33 letters on a phone."""
    return len(row) <= 3 and max(map(len, row)) * len(row) <= 33


def menu_markup(chat_id: int, st: dict) -> tuple[str, InlineKeyboardMarkup]:
    picked = st["picked"] or []
    busy = preparing.get(chat_id, set())
    rows: list[list[tuple[str, str]]] = []
    for item in menu_items(chat_id, st):
        emoji, name = item_label(st, item)
        button = (f"{'✅' if item in picked else '⏳' if item in busy else emoji} {name}", f"pk:{item_key(item)}")
        if rows and fits([text for text, _ in rows[-1]] + [button[0]]):
            rows[-1].append(button)
        else:
            rows.append([button])
    keyboard = [[InlineKeyboardButton(text, callback_data=data) for text, data in row] for row in rows]
    controls = [InlineKeyboardButton("✍️ Свой вариант", callback_data="other")]
    if not st["welcome"]:
        controls.append(InlineKeyboardButton(("✅ " if st["auto"] else "") + "Спорят сами", callback_data="auto"))
    keyboard.append(controls)
    if st["welcome"] and picked:
        keyboard.append([InlineKeyboardButton("▶️ Начать", callback_data="done")])
    elif not st["welcome"] and (busy or set(picked) != set(st["participants"])):
        keyboard.append([InlineKeyboardButton("▶️ Готово", callback_data="done")])

    line = f"👥 {html.escape(people_line(st, picked))}" if picked else ""
    if st["welcome"]:
        text = WELCOME.format(name=html.escape(st["user"])) + "\n\nКого позовём?" + (f"\n{line}" if line else "")
    else:
        text = line or "👥 никого"
    return text, InlineKeyboardMarkup(keyboard)


async def send_menu(bot, chat_id: int) -> None:
    """A fresh menu at the bottom of the chat. Whoever was ticked in the old one stays ticked."""
    refresh()
    st = chat_state(chat_id)
    old, st["menu_msg"] = st["menu_msg"], None
    if st["picked"] is None:
        st["picked"] = list(st["participants"])
    if not st["recs"]:
        st["recs"] = first_recs(st)
    save_state()
    await delete_message(bot, chat_id, old)
    text, markup = menu_markup(chat_id, st)
    msg = await bot.send_message(chat_id, text, reply_markup=markup, parse_mode=ParseMode.HTML)
    st["menu_msg"] = msg.message_id
    save_state()


async def update_menu(bot, chat_id: int) -> None:
    st = chat_state(chat_id)
    if not st["menu_msg"] or st["picked"] is None:
        return
    text, markup = menu_markup(chat_id, st)
    try:
        await bot.edit_message_text(text, chat_id=chat_id, message_id=st["menu_msg"], reply_markup=markup,
                                    parse_mode=ParseMode.HTML)
    except BadRequest as e:
        if "not modified" not in str(e):
            log.warning("Menu not updated: %s", e)
    except NetworkError as e:          # the edit is lost: a fresh menu shows what is ticked now
        log.warning("Menu not updated: %s", e)
        await send_menu(bot, chat_id)


async def close_menu(bot, chat_id: int) -> None:
    """«Начать», «Готово» or simply a message: whoever is ticked is in the chat now, whoever is not has left."""
    st = chat_state(chat_id)
    picked, msg_id, welcome = st["picked"], st["menu_msg"], st["welcome"]
    if picked is None:
        return
    ask = st["ask_msg"] if st["awaiting_add"] else None     # «Кого позвать?» left unanswered is answered by this
    st["picked"] = st["menu_msg"] = st["ask_msg"] = None
    st["awaiting_add"] = False
    removed = [p for p in st["participants"] if p not in picked]
    for pid in removed:
        st["participants"].remove(pid)
    added = [p for p in picked if p not in st["participants"] and persona_of(st, p)]
    added = added[:max(0, MAX_PEOPLE - len(st["participants"]))]
    st["participants"].extend(added)
    entries = []
    if removed:
        names = [persona_of(st, p)["short"] for p in removed]
        entries.append(add_log(st, "n", "", ("Из чата вышли: " if len(names) > 1 else "Из чата вышел(а): ") + ", ".join(names)))
    if added:
        st["welcome"] = False
        names = [persona_of(st, p)["short"] for p in added]
        entries.append(add_log(st, "n", "", ("В чате новые собеседники: " if len(names) > 1 else "В чате новый собеседник: ")
                               + ", ".join(names)))
    save_state()
    await delete_message(bot, chat_id, ask)
    for pid in removed:
        jot(chat_id, f"➖ {persona_of(st, pid)['full']}")
    for pid in added:
        jot(chat_id, f"➕ {persona_of(st, pid)['full']}")
    if added or removed:               # the menu turns into the line of who is in the chat
        text = f"👥 {html.escape(people_line(st, st['participants'])) or 'никого'}"
        if welcome:
            text = WELCOME.format(name=html.escape(st["user"])) + "\n\n" + text
        try:
            await bot.edit_message_text(text, chat_id=chat_id, message_id=msg_id, parse_mode=ParseMode.HTML)
        except TelegramError as e:     # its buttons are dead anyway: «Это сообщение устарело»
            log.warning("Menu not closed: %s", e)
    else:
        await delete_message(bot, chat_id, msg_id)
    if not (added or removed):
        return
    room = room_of(bot, chat_id)
    for pid in removed:
        if pid in room.agents:
            stop_agent(room, pid)
    for entry in entries:
        broadcast(room, {"type": "entry", "entry": entry})
    broadcast(room, people_event(st))
    await sync_agents(room, joined=tuple(added[:1]))     # one of them says hello, the others look on


async def toggle(bot, chat_id: int, item: str, query) -> None:
    st = chat_state(chat_id)
    picked = st["picked"]
    busy = preparing.setdefault(chat_id, set())
    if item in busy:
        await ack(query)
        return
    if item in picked:
        picked.remove(item)
    elif len(picked) + len(busy) >= MAX_PEOPLE:
        await ack(query, f"⛔️ Больше {MAX_PEOPLE} не уместится")
        return
    elif is_ready(st, item):
        picked.append(item)
        suggest(st, item)
    else:
        busy.add(item)
        in_background(prepare(bot, chat_id, item))
    save_state()
    await ack(query)
    await update_menu(bot, chat_id)


async def prepare(bot, chat_id: int, item: str) -> None:
    """Somebody ticked in the menu has no prompt yet, and the model writes one (a minute or two). Then the person is
    ticked in the menu, or joins the chat at once if the menu was closed meanwhile."""
    global running_tasks
    st = chat_state(chat_id)
    name = item[1:] if item.startswith("+") else CATALOG[item]["short"]
    notice = None
    running_tasks += 1
    stop = asyncio.Event()
    tick = asyncio.create_task(keep_typing(bot, chat_id, stop))
    try:
        try:
            pid = await ready_persona(st, item)
        except gonka.GonkaError as e:
            log.error("Persona: %s", e)
            jot(chat_id, f"❌ Не вышло написать агента для «{name}»: {e}")
            pid, notice = None, f"⚠️ Гонка не отвечает, позови ещё раз: {html.escape(name)}"
        else:
            if pid is None:
                notice = f"❌ Не понял, кто это: {html.escape(name)}"
        finally:
            preparing.get(chat_id, set()).discard(item)
            stop.set()
            await tick
        if item.startswith("+") and item in st["recs"]:      # the name in the menu becomes the person
            at = st["recs"].index(item)
            st["recs"].remove(item)
            if pid and pid not in st["recs"]:
                st["recs"].insert(at, pid)
        if pid and st["picked"] is None:
            save_state()
            await join(bot, chat_id, [pid])                   # the menu is closed: the user wanted this one in
        else:
            if pid and pid not in st["picked"] and len(st["picked"]) < MAX_PEOPLE:
                st["picked"].append(pid)
                suggest(st, pid)
            save_state()
            await update_menu(bot, chat_id)
        if notice:
            await say(bot, chat_id, notice)
    except Exception:
        log.exception("Preparing %s", item)
    finally:
        running_tasks -= 1


async def names_to_menu(bot, chat_id: int, names: list[str]) -> None:
    """Names written instead of tapped: they are ticked in a fresh menu, the people they bring to mind come too."""
    st = chat_state(chat_id)
    busy = preparing.setdefault(chat_id, set())
    items = list(dict.fromkeys(find_persona(st, name) or f"+{name[:40]}" for name in names))
    st["recs"] = [*items, *(r for r in st["recs"] if r not in items)]
    full = False
    for item in items:
        if item in st["picked"] or item in busy:
            continue
        if len(st["picked"]) + len(busy) >= MAX_PEOPLE:
            full = True
            break
        if is_ready(st, item):
            st["picked"].append(item)
            suggest(st, item)
        else:
            busy.add(item)
            in_background(prepare(bot, chat_id, item))
    save_state()
    if full:
        await say(bot, chat_id, f"⛔️ Больше {MAX_PEOPLE} не уместится")
    await send_menu(bot, chat_id)


async def ask_name(bot, chat_id: int) -> None:
    st = chat_state(chat_id)
    old = st["ask_msg"]
    st["awaiting_add"] = True
    save_state()
    msg = await bot.send_message(chat_id, "✍️ Кого позвать?")
    st["ask_msg"] = msg.message_id
    save_state()
    await delete_message(bot, chat_id, old)


async def take_names(bot, chat_id: int, msg_id: int, text: str) -> None:
    st = chat_state(chat_id)
    ask, st["ask_msg"] = st["ask_msg"], None
    st["awaiting_add"] = False
    save_state()
    await delete_message(bot, chat_id, ask)
    await delete_message(bot, chat_id, msg_id)      # what the user typed shows up ticked in the menu
    names = split_names(text)
    if st["picked"] is None:           # the menu was closed meanwhile: they come at once
        await add_people(bot, chat_id, names)
    else:
        await names_to_menu(bot, chat_id, names)


# ---------- people ----------

async def join(bot, chat_id: int, pids: list[str]) -> None:
    """Ready people come into the chat one by one, and each says hello."""
    st = chat_state(chat_id)
    room = room_of(bot, chat_id)
    for pid in pids:
        persona = persona_of(st, pid)
        if pid in st["participants"]:
            await say(bot, chat_id, f"{persona['emoji']} {html.escape(persona['short'])} уже здесь")
            continue
        if len(st["participants"]) >= MAX_PEOPLE:
            await say(bot, chat_id, f"⛔️ В чате уже {MAX_PEOPLE}, больше не уместится")
            break
        st["participants"].append(pid)
        st["welcome"] = False
        suggest(st, pid)
        entry = add_log(st, "n", "", f"В чате новый собеседник: {persona['short']}")
        save_state()
        jot(chat_id, f"➕ {persona['full']}")
        await say(bot, chat_id, f"➕ {persona['emoji']} {html.escape(persona['short'])} в чате")
        broadcast(room, {"type": "entry", "entry": entry})
        broadcast(room, people_event(st))
        await sync_agents(room, joined=(pid,))


async def add_people(bot, chat_id: int, names: list[str], quiet: bool = False) -> bool:
    """Bring people into the chat by name, writing an agent for anyone new. False if nobody was recognised.
    `quiet`: the words came from a plain phrase and may not be a request at all, so failures are silent."""
    global running_tasks
    st = chat_state(chat_id)
    recognised = False
    running_tasks += 1
    stop = asyncio.Event()
    tick = asyncio.create_task(keep_typing(bot, chat_id, stop))
    try:
        for name in names[:MAX_PEOPLE]:
            try:
                pid = await ready_persona(st, find_persona(st, name) or f"+{name}")
            except gonka.GonkaError as e:
                log.error("Persona: %s", e)
                jot(chat_id, f"❌ Не вышло написать агента для «{name}»: {e}")
                if not quiet:
                    await say(bot, chat_id, f"⚠️ Гонка не отвечает, позови ещё раз: {html.escape(name)}")
                continue
            if pid is None:
                if not quiet:
                    await say(bot, chat_id, f"❌ Не понял, кто это: {html.escape(name)}")
                continue
            recognised = True
            await join(bot, chat_id, [pid])
    finally:
        running_tasks -= 1
        stop.set()
        await tick
    return recognised


async def remove_person(bot, chat_id: int, pid: str) -> None:
    st = chat_state(chat_id)
    persona = persona_of(st, pid)
    room = room_of(bot, chat_id)
    st["participants"].remove(pid)
    if st["picked"] is not None and pid in st["picked"]:
        st["picked"].remove(pid)
    entry = add_log(st, "n", "", f"Из чата вышел(а): {persona['short']}")
    save_state()
    jot(chat_id, f"➖ {persona['full']}")
    await tell_everyone(room, entry)   # the process stops here
    broadcast(room, people_event(st))
    await say(bot, chat_id, f"➖ {persona['emoji']} {html.escape(persona['short'])} не в чате")


# ---------- handlers ----------

def remember_user(update: Update, st: dict) -> None:
    st["user"] = (update.effective_user.first_name or "Собеседник")[:40]


def commands_for(user_id: int) -> list[BotCommand]:
    return COMMANDS + [BotCommand("invite", "Позвать человека в бот")] if user_id == ADMIN_ID else COMMANDS


async def handle_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/start, /people: the menu. /start with the code of an invitation lets a new person in."""
    user, chat = update.effective_user, update.effective_chat
    invited = bool(user and chat and chat.type == "private" and chat.id == user.id and context.args
                   and not allowed(user.id) and use_invite(context.args[0], user))
    if reject(update):
        return
    chat_id = chat.id
    st = chat_state(chat_id)
    remember_user(update, st)
    if invited:
        log.info("Guest %s came by an invitation", user.id)
        jot(chat_id, "🔗 Вход по приглашению")
        if ADMIN_ID:
            who = f"{user.first_name or 'Гость'}" + (f" @{user.username}" if user.username else "")
            with contextlib.suppress(TelegramError):
                await context.bot.send_message(ADMIN_ID, f"👤 {who} теперь в боте")
    await delete_message(context.bot, chat_id, update.message.message_id)
    if not PUBLIC:      # at startup this fails with "chat not found" until the user has opened the bot
        try:
            await context.bot.set_my_commands(commands_for(chat_id), scope=BotCommandScopeChat(chat_id))
        except TelegramError as e:
            log.warning("Commands for %s not set: %s", chat_id, e)
    await send_menu(context.bot, chat_id)


async def handle_add(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if reject(update):
        return
    chat_id = update.effective_chat.id
    await delete_message(context.bot, chat_id, update.message.message_id)
    if names := split_names(" ".join(context.args)):
        await close_menu(context.bot, chat_id)
        await add_people(context.bot, chat_id, names)
    else:
        await send_menu(context.bot, chat_id)


async def handle_remove(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if reject(update):
        return
    chat_id = update.effective_chat.id
    st = chat_state(chat_id)
    await delete_message(context.bot, chat_id, update.message.message_id)
    names = split_names(" ".join(context.args))
    if not names:
        await send_menu(context.bot, chat_id)
        return
    await close_menu(context.bot, chat_id)
    for name in names:
        pid = find_persona(st, name)
        if pid in st["participants"]:
            await remove_person(context.bot, chat_id, pid)
        else:
            await say(context.bot, chat_id, f"❌ Такого в чате нет: {html.escape(name)}")


async def handle_debate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if reject(update):
        return
    chat_id = update.effective_chat.id
    st = chat_state(chat_id)
    remember_user(update, st)
    await delete_message(context.bot, chat_id, update.message.message_id)
    await close_menu(context.bot, chat_id)
    if not st["participants"]:
        await send_menu(context.bot, chat_id)
        return
    topic = " ".join(context.args).strip()[:MAX_INPUT]
    entry = add_log(st, "u", st["user"], f"Поспорьте вот о чём: {topic}" if topic else "Поспорьте о чём-нибудь, тему выберите сами.")
    if not topic:
        entry["news"] = 1
    save_state()
    jot(chat_id, f"🗣 Спор: {topic or 'тема на их выбор'}")
    if topic:
        await say(context.bot, chat_id, f"🗣 {html.escape(topic)}")
    await tell_everyone(room_of(context.bot, chat_id), entry)


async def handle_reset(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if reject(update):
        return
    chat_id = update.effective_chat.id
    st = chat_state(chat_id)
    await delete_message(context.bot, chat_id, update.message.message_id)
    st["log"].clear()
    broadcast(room_of(context.bot, chat_id), {"type": "reset"})
    save_state()
    jot(chat_id, "🧹 Разговор забыт")
    await say(context.bot, chat_id, "🧹 Разговор забыт")


async def handle_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if reject(update):
        return  # no query.answer(): a private bot stays silent, like a dead one
    chat_id = query.message.chat.id
    st = chat_state(chat_id)
    if query.message.message_id != st["menu_msg"] or st["picked"] is None:
        await ack(query, "Это сообщение устарело")
        await delete_message(context.bot, chat_id, query.message.message_id)
        return
    refresh()
    kind, _, value = query.data.partition(":")
    if kind == "pk":
        item = next((i for i in [*menu_items(chat_id, st), *preparing.get(chat_id, ())] if item_key(i) == value), None)
        if item is None:
            await ack(query)
            await update_menu(context.bot, chat_id)
        else:
            await toggle(context.bot, chat_id, item, query)
    elif kind == "other":
        await ack(query)
        await ask_name(context.bot, chat_id)
    elif kind == "auto":
        st["auto"] = not st["auto"]
        save_state()
        broadcast(room_of(context.bot, chat_id), {"type": "auto", "on": st["auto"]})
        jot(chat_id, f"🔘 Спорят сами: {'да' if st['auto'] else 'нет'}")
        await ack(query)
        await update_menu(context.bot, chat_id)
    elif kind == "done":
        await ack(query)
        await close_menu(context.bot, chat_id)
    else:
        await ack(query)


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if reject(update):
        return
    chat_id = update.effective_chat.id
    st = chat_state(chat_id)
    remember_user(update, st)
    text = update.message.text.strip()[:MAX_INPUT]

    # «✍️ Свой вариант», or a newcomer writing names instead of tapping them
    if st["awaiting_add"] or (st["picked"] is not None and not st["participants"] and looks_like_names(st, text)):
        await take_names(context.bot, chat_id, update.message.message_id, text)
        return
    await close_menu(context.bot, chat_id)
    if match := REMOVE_RE.match(text):
        pids = [find_persona(st, name) for name in split_names(match[1])]
        if pids and all(p in st["participants"] for p in pids):
            for pid in dict.fromkeys(pids):
                await remove_person(context.bot, chat_id, pid)
            return
    if (match := ADD_RE.match(text)) and await add_people(context.bot, chat_id, split_names(match[1]), quiet=True):
        return

    entry = add_log(st, "u", st["user"], text)
    save_state()
    jot(chat_id, f"👤 {st['user']}: {text}")
    if not st["participants"]:
        await send_menu(context.bot, chat_id)
        return
    await tell_everyone(room_of(context.bot, chat_id), entry)


async def handle_other(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if reject(update):
        return
    await update.message.reply_text("🙉 Пока понимаем только текст")


# ---------- guests ----------

def guests_text(link_line: str) -> tuple[str, InlineKeyboardMarkup | None]:
    guests = access["users"]
    text = link_line + (f"\n\n👥 В боте: {', '.join(g['name'] for g in guests.values())}" if guests else "")
    buttons = [[InlineKeyboardButton(f"❌ {g['name']}", callback_data=f"ban:{uid}")] for uid, g in guests.items()]
    return text, InlineKeyboardMarkup(buttons) if buttons else None


async def handle_invite(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/invite (the owner only): a link that lets one more person in."""
    if reject(update) or update.effective_user.id != ADMIN_ID:
        return
    chat_id = update.effective_chat.id
    await delete_message(context.bot, chat_id, update.message.message_id)
    link = f"https://t.me/{context.bot.username}?start={make_invite()}"
    journal("🔗 Новая ссылка-приглашение")
    text, markup = guests_text(f"🔗 Ссылка на одного человека, действует {INVITE_DAYS} дней:\n{link}")
    await context.bot.send_message(chat_id, text, reply_markup=markup, disable_web_page_preview=True)


async def handle_guest_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """❌ under the invitation: the guest is out, the guest's agents stop."""
    query = update.callback_query
    if reject(update) or update.effective_user.id != ADMIN_ID:
        return
    uid = query.data.partition(":")[2]
    guest = access["users"].pop(uid, None)
    save_access()
    await ack(query, f"⛔️ {guest['name']} больше не в боте" if guest else None)
    if guest:
        journal(f"⛔️ Доступ закрыт: {guest['name']}")
        if room := rooms.get(int(uid)):
            for pid in list(room.agents):
                stop_agent(room, pid)
        with contextlib.suppress(TelegramError):
            await context.bot.delete_my_commands(scope=BotCommandScopeChat(int(uid)))
    link_line = (query.message.text or "").split("\n\n👥")[0]
    text, markup = guests_text(link_line)
    with contextlib.suppress(BadRequest):
        await query.edit_message_text(text, reply_markup=markup, disable_web_page_preview=True)


last_error_notice = 0.0


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Log every error; the user gets a short notice, the admin the details (at most once a minute)."""
    global last_error_notice
    if update is None and isinstance(context.error, NetworkError) and not isinstance(context.error, BadRequest):
        log.warning("Telegram unreachable for a moment: %s", context.error)  # polling: PTB repeats it itself
        return
    log.error("Unhandled error", exc_info=context.error)
    if not isinstance(update, Update) or not is_allowed(update):
        return  # strangers get nothing
    try:
        await context.bot.send_message(update.effective_chat.id, "⚠️ Что-то пошло не так, попробуй ещё раз")
        if ADMIN_ID and time.monotonic() - last_error_notice >= 60:
            last_error_notice = time.monotonic()
            await context.bot.send_message(ADMIN_ID, f"⚠️ Ошибка в боте: {type(context.error).__name__}: {str(context.error)[:500]}")
    except TelegramError:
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


async def import_error() -> str:
    """What breaks the new code on start (a name missing from another module, say), or "". Compiling doesn't see it,
    and a bot that can't start goes round in a crash loop."""
    check = await asyncio.create_subprocess_exec(sys.executable, "-c", "import bot, agent", cwd=BOT_DIR,
                                                 stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    try:
        _, err = await asyncio.wait_for(check.communicate(), 60)
    except asyncio.TimeoutError:
        check.kill()
        return ""
    return err.decode(errors="replace").strip() if check.returncode else ""


async def maybe_restart(app: Application) -> bool:
    """Exit (systemd restarts us) if the code changed and nothing is running. The chat is a fiction,
    so a restart stays out of it."""
    global STARTUP_FINGERPRINT
    if running_tasks or any(room.typing for room in rooms.values()) or code_fingerprint() == STARTUP_FINGERPRINT:
        return False
    try:
        for path in BOT_DIR.glob("*.py"):
            py_compile.compile(str(path), doraise=True)
        error = await import_error()
    except py_compile.PyCompileError as e:
        error = e.msg
    if error:
        log.error("New code is broken, not restarting: %s", error)
        if ADMIN_ID:
            await app.bot.send_message(ADMIN_ID, "⚠️ Код бота изменён, но содержит ошибку, перезапуск отменён:\n" + error[-3000:])
        STARTUP_FINGERPRINT = code_fingerprint()
        return False
    log.info("Code changed, restarting")
    save_state()
    os.kill(os.getpid(), 15)
    return True


async def periodic_check(context: ContextTypes.DEFAULT_TYPE) -> None:
    await maybe_restart(context.application)


COMMANDS = [
    BotCommand("people", "Кто в чате"),
    BotCommand("add", "Позвать: /add Платон"),
    BotCommand("remove", "Убрать: /remove Кант"),
    BotCommand("debate", "Пусть поспорят: /debate тема"),
    BotCommand("reset", "Забыть разговор"),
]


async def on_startup(app: Application) -> None:
    activity_log.cleanup()
    for chat_id in list(state):
        merge_duplicates(chat_state(int(chat_id)))
    save_state()
    for chat_id in list(state):        # a process for every participant: fine for a private bot with few chats
        if allowed(int(chat_id)):
            await sync_agents(room_of(app.bot, int(chat_id)))
    if PUBLIC:
        await app.bot.set_my_commands(COMMANDS)
        return
    # menu only in the allowed chats: strangers see no sign of life
    await app.bot.delete_my_commands()
    for uid in {*ALLOWED_IDS, *map(int, access["users"])}:
        try:
            await app.bot.set_my_commands(commands_for(uid), scope=BotCommandScopeChat(uid))
        except TelegramError as e:  # "chat not found" until the user opens the bot
            log.warning("Commands for %s not set: %s", uid, e)


async def on_shutdown(app: Application) -> None:
    stopping = [proc for room in rooms.values() for proc in room.agents.values()]
    for room in rooms.values():
        for pid in list(room.agents):
            stop_agent(room, pid)
    if stopping:                       # or Python complains about their pipes on the way out
        await asyncio.wait([asyncio.create_task(proc.wait()) for proc in stopping], timeout=3)


def main() -> None:
    if not TOKEN:
        sys.exit(f"Set TELEGRAM_BOT_TOKEN in {BOT_DIR / '.env'}")
    if not gonka.API_KEY:
        sys.exit(f"Set GONKA_API_KEY in {BOT_DIR / '.env'}")
    app = (Application.builder().token(TOKEN)
           .request(TgRequest(connection_pool_size=256))   # 256 — the pool PTB itself gives the bot
           .concurrent_updates(True).post_init(on_startup).post_shutdown(on_shutdown).build())
    app.add_handler(CommandHandler(["start", "people"], handle_start))
    app.add_handler(CommandHandler("add", handle_add))
    app.add_handler(CommandHandler("remove", handle_remove))
    app.add_handler(CommandHandler("debate", handle_debate))
    app.add_handler(CommandHandler("reset", handle_reset))
    app.add_handler(CommandHandler("invite", handle_invite))
    app.add_handler(CallbackQueryHandler(handle_guest_button, pattern=r"^ban:"))
    app.add_handler(CallbackQueryHandler(handle_button, pattern=r"^(pk:|rm:|other$|auto$|done$|add$)"))
    app.add_handler(MessageHandler(filters.UpdateType.MESSAGE & filters.TEXT & ~filters.COMMAND, handle_message))
    app.add_handler(MessageHandler(filters.UpdateType.MESSAGE & ~filters.TEXT & ~filters.COMMAND, handle_other))
    app.add_error_handler(on_error)
    app.job_queue.run_repeating(periodic_check, interval=30, first=30)
    log.info("Bot started, %s, model %s", "public" if PUBLIC else f"allowed users: {sorted(ALLOWED_IDS)}, guests: {len(access['users'])}",
             gonka.MODEL)
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
