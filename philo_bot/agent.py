#!/usr/bin/env python3
"""One participant of the chat, a process of its own.

Nobody tells an agent when to speak. It reads what appears in the chat and, like a person with a phone, decides
for itself: write now, wait and look again, or keep quiet. When a pause drags on it may break it. Several may
write at once, as people do; somebody who sees that the chat has moved on while typing thinks again.

The bot (bot.py) only carries messages: JSON lines come in through stdin and go out through stdout, and when
stdin closes the agent is gone. All the agent needs to know is in the conversation itself, so that it survives
a restart: it tires of a talk the user has left (stamina) and doesn't revive a chat without the user for ever
(AUTO_LIMIT). Those two are what keeps the tokens from running away.
"""

import asyncio
import json
import logging
import os
import random
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from typing import NamedTuple
from zoneinfo import ZoneInfo

import httpx

import gonka
from personas import COMMON, DECIDE, TEMPERS, mentions, name_stem, norm, stem

SPEED = float(os.environ.get("AGENT_SPEED", "1"))     # the tests live faster than people
AUTO_HOURS = range(*map(int, os.environ.get("AGENT_HOURS", "9-23").split("-")))   # they don't wake anybody up at night
NEWS_FEED = os.environ.get("NEWS_FEED", "https://feeds.bbci.co.uk/russian/rss.xml")
TZ = ZoneInfo("Asia/Ho_Chi_Minh")
MONTHS = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()

HISTORY_SENT = 40          # messages an agent keeps in mind
MAX_REPLY = 800            # characters of a message: a backstop, the model is asked for much less
TOPIC_CHARS = 300
READ_SPEED = 60            # characters per second
BURST = 1.5                # a message right after another one is read together with it
TYPING_SPEED = 25          # characters per second
TYPING_TIME = (2, 8)       # seconds of "typing…" in the chat
RETHINKS = 2               # a draft overtaken by the chat is reconsidered this many times, then it just goes out
WAIT_RANGE = (5, 180)
MAX_WAITS = 3              # "I'll wait" in a row with nothing new: after that it is silence
ANSWER_PAUSE = (20, 45)    # somebody who kept quiet looks again if the user is still left without an answer
NUDGES = 2                 # the last time it is "answer at least something"
ANSWER_WINDOW = 600        # a question older than this is not waiting for an answer any more
REVIVAL_GAP = 150          # a message after a pause this long starts a new stretch of talk
AUTO_LIMIT = 2             # new stretches of talk nobody asked for, since the user last wrote
AUTO_PAUSE = (2 * 3600, 6 * 3600)   # after they revived the chat once, the next silence lasts this long
NEW_TOPIC_AFTER = 3600     # after this much silence the old topic is cold

NEW, WAITED, NUDGE, LULL, JOINED = "new", "waited", "nudge", "lull", "joined"
WRITE, WAIT, SILENT = "ПИШУ", "ЖДУ", "МОЛЧУ"

LENGTHS = (["одна короткая фраза, до 100 знаков."] * 3 + ["1–2 предложения, до 220 знаков."] * 5
           + ["до 3–4 предложений, не больше 400 знаков."] * 3)
# A move that only rebuts narrows the talk down to a quarrel over words, so most of these open it up.
MOVES = [
    "Возрази по сути и покажи на живом примере, почему довод не работает.",
    "Задай автору прямой неудобный вопрос, от которого не отвертеться.",
    "Подними ставки: покажи, чем это кончается в жизни конкретного человека.",
    "Вспомни настоящий случай из своей биографии, который меняет картину.",
    "Скажи, что спор на самом деле о другом, и назови, о чём.",
    "Признай, что довод задел, и тут же зайди с другой стороны.",
    "Доведи мысль до абсурда: что будет, если так начнут жить все?",
    "Подколи, но с мыслью внутри.",
    "Предложи мысленный эксперимент из сегодняшней жизни, на котором видно, кто прав.",
]
# For somebody who stayed out of it for a while: a third voice is what breaks a two-person circle.
ENTRY_MOVES = [
    "Вклинься в спор со стороны и покажи, что промахнулись все, кто говорил до тебя.",
    "Вклинься в спор: поддержи кого-то одного доводом, которого тот сам не заметил.",
    "Вклинься в спор: они обсуждают не то, настоящий вопрос другой. Назови его.",
]
# A conversation stops when nobody is asked anything, so somebody about to leave it turns to the user.
USER_HOOKS = [
    "Повернись к человеку по имени {user} и спроси о чём-то конкретном из личной жизни, что решает этот спор.",
    "Повернись к человеку по имени {user} и поставь перед конкретным выбором: чью сторону занять и почему.",
    "Повернись к человеку по имени {user}: зацепись за сказанное этим человеком раньше и спроси, как всё выглядит теперь.",
]
NEWS_RE = re.compile(r"новост|сегодня|что происходит|в мире|на этой неделе", re.I)
JOIN_NOTE = "Тебя только что позвали в чат. Поздоровайся в своей манере и сразу вклинься в разговор, а если разговора нет, начни свой."
FIRST_NOTE = ("Человек по имени {user} только что открыл этот чат и позвал {whom}. Поздоровайся коротко, по-своему, "
              "и сразу заведи разговор: спроси этого человека о чём-то живом из его жизни или скажи спорную мысль о сегодняшнем дне. "
              "Лекций о себе не читай.")
LULL_NOTE = ("В чате давно тихо. Нарушать тишину никто не обязан. Но если разговор не отпускает или мысль пришла позже, "
             "можешь написать первым: новая сторона, случай, вопрос, который никто не задал. Сказанное не пересказывай, обращайся ко всем сразу. "
             "О паузе и о том, кто молчал, не пиши ни слова: просто продолжай о деле.")
TOPIC_NOTE = ("В чате давно тихо, прошлый разговор остыл. Если хочется, заведи разговор сам, ни к кому не обращаясь с приветствием: зацепись за новость "
              "из заголовков или за обычную житейскую вещь, которая тебя раздражает или занимает, и скажи о ней что-то спорное. "
              "О паузе и о прошлом разговоре не пиши ни слова.")
# What the user writes to close a talk («ок», «спасибо», «пока»): nobody talks on after it.
CLOSING_WORDS = {"ок", "окей", "ok", "okay", "ага", "угу", "ясно", "понятно", "понял", "поняла", "хорошо", "ладно", "отлично",
                 "спасибо", "спс", "благодарю", "большое", "огромное", "все", "пока", "всем", "до", "завтра", "встречи",
                 "спокойной", "доброй", "ночи"}
# Talk about the talk: how long they have argued, that it goes round in circles, that it is over. Nobody needs it.
ABOUT_TALK_RE = re.compile(r"мы (тут|здесь) (уже )?(час|полчаса|два часа|все утро|весь день|столько)"
                           r"|(уже )?(час|полчаса|все утро|весь день) (спорим|судим|говорим|обсуждаем|болтаем)"
                           r"|(ходим|ходите|крутимся|кружим) по кругу|спор (пошел|идет|ходит) по кругу|буксуе|из пустого в порожнее"
                           r"|разговор (окончен|закончен|исчерпан|умер|затих)|закроем тему|на этом (все|закончим)"
                           r"|допрашива\w* пустот|закрыл\w* (чат|телефон|ноутбук|разговор|диалог)")
# …and about the user who doesn't write: that he keeps quiet, has gone, will come back.
ABOUT_USER_RE = re.compile(r"молч|не отвеча|не ответил|ушел|ушла|пропал|тишин|без него|без нее|вернется|вернешься|вернетесь")
LATIN = dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
                 "a b v g d e e zh z i y k l m n o p r s t u f kh ts ch sh sch _ y _ e yu ya".split()))

logging.basicConfig(format="%(asctime)s %(levelname)s agent: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("agent")


def nap(seconds: float):
    return asyncio.sleep(seconds / SPEED)


def ago(ts: float) -> float:
    return (time.time() - ts) * SPEED


def words(seconds: float) -> str:
    if seconds < 90:
        return f"{int(seconds)} с"
    return f"{round(seconds / 60)} мин" if seconds < 5400 else f"{round(seconds / 3600)} ч"


def today() -> str:
    now = datetime.now(TZ)
    return f"{now.day} {MONTHS[now.month - 1]} {now.year}"


def typing_time(text: str) -> float:
    return min(max(len(text) / TYPING_SPEED, TYPING_TIME[0]), TYPING_TIME[1])


def closing(text: str) -> bool:
    """«ок», «спасибо большое», «👍»: the user closes the talk, nothing in it waits for an answer."""
    if "?" in text:
        return False
    found = re.findall(r"[a-zа-я]+", norm(text))
    return bool(text.strip()) and len(found) <= 5 and all(w in CLOSING_WORDS for w in found)


def translit(name: str) -> str:
    return "".join(LATIN.get(c, c) for c in name.lower()).replace("_", "")


def in_daytime(delay: float) -> float:
    """`delay` seconds from now, or the following morning if that falls on the night."""
    now = datetime.now(TZ)
    when = now + timedelta(seconds=delay)
    if when.hour in AUTO_HOURS:
        return delay
    morning = when.replace(hour=AUTO_HOURS.start, minute=random.randint(0, 59), second=0)
    if when.hour >= AUTO_HOURS.stop:
        morning += timedelta(days=1)
    return (morning - now).total_seconds()


# ---------- what the model answers ----------

CJK_RE = re.compile(r"[぀-ヿ㐀-鿿가-힯]")
DECISION_RE = re.compile(rf"^[\W_]*({WRITE}|{WAIT}|{SILENT})\b[^\S\n]*(.*)$", re.M)
LAST_WORD_RE = re.compile(rf"\b({WAIT}|{SILENT})\b[^\S\n]*(\d*)[\W_]*\Z")
KEYWORD_RE = re.compile(rf"\b(?:{WRITE}|{WAIT}|{SILENT})\b")
THOUGHT_RE = re.compile(r"^[\W_]*МЫСЛЬ[\W_]*(.+)$", re.M)


class Decision(NamedTuple):
    kind: str
    text: str = ""       # ПИШУ: the message
    wait: int = 0        # ЖДУ: seconds
    thought: str = ""


def clean_reply(text: str, persona: dict) -> str:
    """The agent's text ready for the chat."""
    text = text.strip()
    names = "|".join(re.escape(n) for n in (persona["short"], persona["full"]))
    text = re.sub(rf"^[\s*_\"«]*(?:{names})[\s*_]*:[\s*_]*", "", text, flags=re.I)
    text = text.replace("**", "").replace("__", "")
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if len(text) > 1 and text[0] in "\"«" and text[-1] in "\"»" and not re.search(r"[\"«»]", text[1:-1]):
        text = text[1:-1].strip()
    if not text:
        raise ValueError("empty answer")
    if CJK_RE.search(text):
        raise ValueError("wrong language")
    if len(text) > MAX_REPLY:
        cut = max(text.rfind(c, 0, MAX_REPLY) for c in ".!?")
        text = text[:cut + 1] if cut > MAX_REPLY // 2 else text[:MAX_REPLY] + "…"
    return text


def parse_decision(answer: str, persona: dict) -> Decision:
    """МЫСЛЬ, then ПИШУ with the message, ЖДУ with seconds, or МОЛЧУ. A model sometimes runs them into one line."""
    match = DECISION_RE.search(answer) or LAST_WORD_RE.search(answer)
    if not match:
        raise ValueError(f"no decision: {answer[:100]!r}")
    thought = THOUGHT_RE.search(answer[:match.end()])
    thought = thought[1].strip() if thought else ""
    kind, rest = match[1], match[2]
    if echoed := list(KEYWORD_RE.finditer(rest)):      # the line of the format copied, the choice comes last
        kind, rest = echoed[-1][0], rest[echoed[-1].end():]
    if kind == WRITE:
        return Decision(WRITE, clean_reply(f"{rest.lstrip(' :—-')}\n{answer[match.end():]}", persona), thought=thought)
    if kind == WAIT:
        seconds = re.search(r"\d+", rest)
        return Decision(WAIT, wait=min(max(int(seconds[0]), WAIT_RANGE[0]), WAIT_RANGE[1]) if seconds else 30, thought=thought)
    return Decision(SILENT, thought=thought)


# ---------- news: the agents know the model's past, the headlines give them today ----------

news_cache: tuple[float, list[str]] = (0.0, [])


async def headlines() -> list[str]:
    global news_cache
    if time.time() - news_cache[0] < 3600:
        return news_cache[1]
    titles: list[str] = []
    try:
        response = await gonka.http.get(NEWS_FEED, timeout=10, follow_redirects=True)
        response.raise_for_status()
        titles = [t.text.strip() for t in ET.fromstring(response.content).iterfind("./channel/item/title") if t.text]
    except (httpx.HTTPError, ET.ParseError) as e:
        log.warning("News feed: %s", e)
    news_cache = (time.time(), titles[:15])
    return news_cache[1]


# ---------- the person ----------

class Agent:
    def __init__(self, hello: dict) -> None:
        self.id = hello["id"]
        self.persona = hello["persona"]
        self.temper = TEMPERS.get(self.persona.get("temper"), TEMPERS["обычный"])
        self.people: list[str] = hello["people"]
        self.names: dict[str, list[str]] = hello.get("names") or {}    # how each of them may be called
        self.user: str = hello["user"]
        self.auto: bool = hello["auto"]
        self.joined: bool = hello["joined"]
        self.log: list[dict] = []
        self.heard = 0                 # entries are numbered as they arrive
        self.read = 0                  # everything up to this number has been read
        for entry in hello["log"]:
            self.remember(entry)
        self.read = self.heard
        if waiting := self.waiting_user():     # the bot went down before anybody answered
            self.read = waiting["n"] - 1
        self.alarm: tuple[float, str] | None = None
        self.waits = self.nudges = self.lulls = 0
        self.thought = ""              # what it had in mind the last time it looked
        self.typing = False
        self.changed = asyncio.Event()     # something to look at, or the plans have changed
        self.user_wrote = asyncio.Event()  # whatever it was thinking about is out of date
        self.delivered = asyncio.Event()

    def tell(self, **event) -> None:
        sys.stdout.write(json.dumps(event, ensure_ascii=False) + "\n")
        sys.stdout.flush()

    def show_typing(self, on: bool) -> None:
        if on != self.typing:
            self.typing = on
            self.tell(type="typing", on=on)

    # ----- what happens in the chat -----

    def remember(self, entry: dict) -> None:
        self.heard += 1
        self.log.append({**entry, "n": self.heard})
        del self.log[:-HISTORY_SENT]

    def on_event(self, event: dict) -> None:
        kind = event["type"]
        if kind == "entry":
            self.on_entry(event["entry"])
        elif kind == "people":
            self.people = event["people"]
            self.names = event.get("names") or self.names
        elif kind == "undelivered":
            self.delivered.set()
        elif kind == "reset":
            self.log.clear()
            self.read = self.heard
            self.alarm = None
            self.thought = ""
            self.user_wrote.set()
            self.changed.set()
        elif kind == "auto":
            self.auto = event["on"]
            self.plan_lull()
            self.changed.set()

    def on_entry(self, entry: dict) -> None:
        self.remember(entry)
        if entry["id"] == self.id:
            self.delivered.set()
        elif entry["k"] != "n":
            self.waits = self.nudges = self.lulls = 0
            self.changed.set()
            if entry["k"] == "u":
                self.user = entry["name"]
                self.user_wrote.set()

    # ----- facts about the conversation, all of them taken from the conversation itself -----

    def is_mine(self, entry: dict) -> bool:
        return entry["id"] == self.id

    def unread(self, since: int | None = None) -> list[dict]:
        since = self.read if since is None else since
        return [e for e in self.log if e["n"] > since and e["k"] != "n" and not self.is_mine(e)]

    def last_message(self) -> dict | None:
        return next((e for e in reversed(self.log) if e["k"] != "n"), None)

    def last_user_message(self) -> dict | None:
        return next((e for e in reversed(self.log) if e["k"] == "u"), None)

    def expects_answer(self, text: str) -> bool:
        return "?" in text or len(text.split()) > 2 or mentions(self.persona, text)

    def waiting_user(self) -> dict | None:
        """The user's message that nobody has answered yet, if there is one."""
        last = self.last_message()
        if last and last["k"] == "u" and ago(last["ts"]) < ANSWER_WINDOW and self.expects_answer(last["t"]):
            return last
        return None

    def spoken(self) -> int:
        """Own messages in this stretch of talk: since the user wrote or somebody broke a long silence."""
        count = 0
        for entry in reversed(self.log):
            if entry["k"] == "u":
                break
            count += self.is_mine(entry)
            if entry.get("o"):
                break
        return count

    def revivals(self) -> int:
        """How many times they have started talking on their own since the user last wrote."""
        count = 0
        for entry in reversed(self.log):
            if entry["k"] == "u":
                return count
            count += bool(entry.get("o"))
        return AUTO_LIMIT              # nobody has asked them for anything at all

    def reviving(self) -> bool:
        """Nobody is waiting for anything, and it has been quiet for a while."""
        last = self.last_message()
        return bool(last) and not self.waiting_user() and ago(last["ts"]) >= REVIVAL_GAP

    def meant_for_others(self, text: str) -> list[str]:
        if mentions(self.persona, text):
            return []
        return [p for p in self.people
                if p != self.persona["short"] and mentions({"aliases": self.names.get(p) or [stem(p)]}, text)]

    def closed(self) -> bool:
        """The user's last word closed the talk («ок», «спасибо»), and nobody has started a new one since."""
        for entry in reversed(self.log):
            if entry.get("o"):
                return False
            if entry["k"] == "u":
                return closing(entry["t"])
        return False

    def to_user(self, text: str) -> bool:
        return mentions({"aliases": [name_stem(self.user), translit(self.user)]}, text)

    def asked_user(self) -> dict | None:
        """A question one of them put to the user since the user last wrote. The user answers when he wants to."""
        for entry in reversed(self.log):
            if entry["k"] == "u":
                return None
            if entry["k"] == "p" and "?" in entry["t"] and self.to_user(entry["t"]):
                return entry
        return None

    def user_away(self) -> bool:
        said = self.last_user_message()
        return not said or ago(said["ts"]) > ANSWER_WINDOW or self.closed()

    def pointless(self, text: str) -> str:
        """Why a message must not go out, if so: the user left alone with questions, or talk about the talk."""
        if self.waiting_user():
            return ""              # an answer to the user may be about anything
        if ABOUT_TALK_RE.search(norm(text)):
            return "реплика о самом разговоре"
        if self.to_user(text) and self.asked_user():
            return f"к человеку по имени {self.user} уже обратились, ждём его"
        if self.to_user(text) and self.user_away() and ABOUT_USER_RE.search(norm(text)):
            return f"реплика о том, что {self.user} молчит"
        return ""

    def may_speak(self) -> bool:
        if self.waiting_user():
            return True
        if self.reviving():
            return self.auto and self.revivals() < AUTO_LIMIT
        if self.closed():
            return False
        return self.spoken() < self.temper["stamina"]

    # ----- plans -----

    def set_alarm(self, delay: float, why: str) -> None:
        self.alarm = (time.monotonic() + delay / SPEED, why)

    def plan(self, decision: Decision | None = None) -> None:
        """When to look at the chat again if nobody writes anything."""
        if decision and decision.kind == WAIT and self.waits < MAX_WAITS:
            self.waits += 1
            self.set_alarm(min(decision.wait, ANSWER_PAUSE[1]) if self.waiting_user() else decision.wait, WAITED)
        elif self.waiting_user() and self.nudges < NUDGES:
            self.nudges += 1
            self.set_alarm(random.uniform(*ANSWER_PAUSE), NUDGE)
        else:
            self.plan_lull()

    def plan_lull(self) -> None:
        """Everybody has a limit to how long a silence they can stand, and it grows if nothing comes to mind."""
        last = self.last_message()
        if not self.auto or not last or self.revivals() >= AUTO_LIMIT:
            self.alarm = None
            return
        patience = random.uniform(*(AUTO_PAUSE if self.revivals() or self.closed() else self.temper["patience"]))
        left = patience * 2 ** self.lulls - ago(last["ts"])
        self.set_alarm(in_daytime(max(left, random.uniform(30, 300))), LULL)   # after a restart not all at once

    # ----- life -----

    async def life(self) -> None:
        if self.joined:
            await self.act(JOINED)
        else:
            self.plan()
        while True:
            await self.act(await self.next_reason())

    async def next_reason(self) -> str:
        """Sleep until something makes this person look at the chat."""
        while True:
            self.changed.clear()
            if self.unread():
                return NEW
            timeout = None
            if self.alarm:
                timeout = self.alarm[0] - time.monotonic()
                if timeout <= 0:
                    why, self.alarm = self.alarm[1], None
                    return why
            try:
                await asyncio.wait_for(self.changed.wait(), timeout)
            except asyncio.TimeoutError:
                pass

    async def read_chat(self) -> None:
        """A person doesn't stare at the chat: it takes a moment to notice a message and to read it."""
        fresh = self.unread()
        if not fresh:
            return
        low, high = self.temper["read"]
        urgent = fresh[-1]["k"] == "u" or any(mentions(self.persona, e["t"]) for e in fresh)
        await nap((low if urgent else random.uniform(low, high)) + min(sum(len(e["t"]) for e in fresh) / READ_SPEED, 10))
        for _ in range(5):             # a burst of messages is answered as one
            heard = self.heard
            await nap(BURST)
            if self.heard == heard:
                break

    async def unless_user_writes(self, work):
        """The result of `work`, or None if the user wrote first: then there is no point in finishing it."""
        job = asyncio.ensure_future(work)
        interrupted = asyncio.ensure_future(self.user_wrote.wait())
        try:
            await asyncio.wait({job, interrupted}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            interrupted.cancel()
        if job.done():
            return job.result()
        job.cancel()
        return None

    async def type_out(self, text: str) -> bool:
        await nap(typing_time(text))
        return True

    async def send(self, text: str) -> None:
        self.delivered.clear()
        self.tell(type="say", text=text, opener=self.reviving())
        try:
            await asyncio.wait_for(self.delivered.wait(), 60)
        except asyncio.TimeoutError:
            log.warning("%s: no word about the message", self.id)

    def record(self, decision: Decision) -> None:
        self.thought = decision.thought
        label = {WRITE: "пишет", SILENT: "молчит"}.get(decision.kind, f"ждёт {decision.wait} с")
        self.tell(type="thought", text=f"{label}: {decision.thought}".rstrip(": "), tokens=gonka.tokens_spent)

    async def act(self, why: str) -> None:
        """Look at the chat, think and perhaps write. What was thought up may turn out to be late."""
        if why != JOINED and not self.may_speak():
            self.read = self.heard
            self.plan()
            return
        draft, rethinks = None, 0
        greeting = why == JOINED       # the user has just called this one in: he says hello whatever the chat was about
        self.lulls += why == LULL      # whatever comes of it, including Gonka being down: the next look is later
        try:
            while True:
                if why == NEW:
                    await self.read_chat()
                if not self.log and why != JOINED:
                    return             # the chat was reset
                self.user_wrote.clear()
                mark, since = self.heard, self.read
                self.read = self.heard
                self.show_typing(bool(self.waiting_user()))    # the user shouldn't wonder if anybody is there
                try:
                    decision = await self.unless_user_writes(self.think(why, draft, since))
                except gonka.GonkaError as e:
                    self.tell(type="error", text=str(e))
                    self.plan()
                    return
                if decision is None:
                    why = NEW
                    if not greeting and self.closed():   # the user closed the talk while this one was thinking
                        self.read = self.heard
                        self.plan()
                        return
                    continue
                if decision.kind == WRITE and not greeting and (reason := self.pointless(decision.text)):
                    decision = Decision(SILENT, thought=f"{decision.thought} [не отправил: {reason}]".strip())
                self.record(decision)
                if decision.kind != WRITE:
                    self.plan(decision)
                    return
                self.show_typing(True)
                typed = await self.unless_user_writes(self.type_out(decision.text))
                if (not typed or self.heard != mark) and rethinks < RETHINKS:
                    draft, why, rethinks = decision.text, NEW, rethinks + 1
                    if not greeting and self.closed():   # …or while it was typing
                        self.read = self.heard
                        self.plan()
                        return
                    continue
                if not greeting:               # the chat may have changed while it was typing
                    reason = "разговор закрыт" if self.closed() else self.pointless(decision.text)
                    if reason:
                        self.tell(type="thought", text=f"не отправил: {reason}", tokens=gonka.tokens_spent)
                        self.plan()
                        return
                await self.send(decision.text)
                self.plan()
                return
        finally:
            self.show_typing(False)

    # ----- thinking -----

    async def think(self, why: str, draft: str | None, since: int) -> Decision:
        news: list[str] = []
        if self.wants_news(why) and (found := await headlines()):
            news = random.sample(found, min(8, len(found)))
        messages = [{"role": "system", "content": self.character()},
                    {"role": "user", "content": self.view(why, draft, since, news)}]
        return await gonka.ask(messages, lambda answer: parse_decision(answer, self.persona))

    def character(self) -> str:
        people = ", ".join([self.user, *(p for p in self.people if p != self.persona["short"])])
        return "\n\n".join([COMMON.format(date=today(), people=people, user=self.user), self.persona["prompt"],
                            DECIDE.format(user=self.user)])

    def wants_news(self, why: str) -> bool:
        said = self.last_user_message()
        last = self.last_message()
        return ((why == LULL and last and ago(last["ts"]) >= NEW_TOPIC_AFTER)
                or bool(said and (said.get("news") or NEWS_RE.search(said["t"]))))

    def line(self, entry: dict) -> str:
        if entry["k"] == "n":
            return f"[{entry['t']}]"
        return f"{datetime.fromtimestamp(entry['ts'], TZ):%H:%M} {'Ты' if self.is_mine(entry) else entry['name']}: {entry['t']}"

    def view(self, why: str, draft: str | None, since: int, news: list[str]) -> str:
        """The whole chat and the situation as this person sees them right now."""
        fresh = self.unread(since)
        lines = []
        for entry in self.log:
            if fresh and entry is fresh[0]:
                lines.append("— дальше то, чего ты ещё не читал —")
            lines.append(self.line(entry))
        notes = [f"Сейчас {datetime.now(TZ):%H:%M}."]
        last = self.last_message()
        pause = ago(last["ts"]) if last else 0
        said = self.last_user_message()
        waiting = self.waiting_user()
        if why == JOINED:
            talked = any(e["k"] != "n" for e in self.log)
            whom = "тебя и остальных" if len(self.people) > 1 else "тебя"
            notes.append(JOIN_NOTE if talked else FIRST_NOTE.format(user=self.user, whom=whom))
        elif why == LULL:
            notes.append(TOPIC_NOTE if pause >= NEW_TOPIC_AFTER else LULL_NOTE)
        elif why == WAITED:
            notes.append("Ты решил подождать, время вышло.")
        if waiting and why == NUDGE and self.nudges >= NUDGES:
            notes.append(f"Сообщение человека по имени {self.user} уже {words(ago(waiting['ts']))} без ответа, все молчат. Так не оставляют: ответь сейчас, хотя бы коротко.")
        elif waiting and why == NUDGE:
            notes.append(f"Сообщение человека по имени {self.user} уже {words(ago(waiting['ts']))} без ответа, все молчат. Посмотри на него ещё раз.")
        elif waiting and (others := self.meant_for_others(waiting["t"])):
            notes.append(f"Последнее сообщение обращено не к тебе, а вот к кому: {', '.join(others)}. Дождись ответа, если только совсем не можешь стерпеть.")
        elif waiting:
            notes.append(f"Сообщение человека по имени {self.user} пока без ответа. Остальные тоже его прочитали и тоже решают прямо сейчас. "
                         "Если пишешь, отвечай именно на него, а не на то, о чём спорили до него.")
        elif said and said not in fresh:
            notes.append(f"Разговор начался вот с чего: «{said['t'][:TOPIC_CHARS]}». Если ушли в спор о словах, вернись к сути.")
        if any(mentions(self.persona, e["t"]) for e in fresh):
            notes.append("Тебя только что назвали по имени.")
        if not waiting and (asked := self.asked_user()):
            who = "Ты" if self.is_mine(asked) else asked["name"]
            notes.append(f"{who} уже спросил человека по имени {self.user}: «{asked['t'][:TOPIC_CHARS]}». Этот человек ответит, когда захочет. "
                         "К нему не обращайся, не переспрашивай и не обсуждай, что он молчит: говори с остальными о деле или молчи.")
        if not waiting and (mine := self.spoken()):
            notes.append(f"Твоих реплик в этом разговоре уже: {mine}.")
        if self.thought:
            notes.append(f"Что ты думал, когда смотрел в чат в прошлый раз: {self.thought}")
        if draft:
            notes.append(f"Ты уже набрал, но ещё не отправил: «{draft}». Пока ты набирал, появились новые сообщения. Если реплика всё ещё к месту, "
                         "пиши её как есть или поправь. Если твоя мысль уже прозвучала хотя бы наполовину или разговор ушёл, сотри черновик: так делают все.")
        notes.append(self.how_to_write(why, bool(waiting), said in fresh))
        if news:
            notes.append("Свежие заголовки, можно опереться на них, если это к месту, подробностей не выдумывай:\n"
                         + "\n".join(f"- {t}" for t in news))
        notes.append("Реши сам и ответь в заданном виде.")
        return "Переписка:\n" + "\n".join(lines or ["(пока пусто)"]) + "\n\n" + "\n".join(notes)

    def how_to_write(self, why: str, waiting: bool, user_just_wrote: bool) -> str:
        length = f"Длина реплики, если напишешь: {random.choice(LENGTHS)}"
        if waiting or why == JOINED:
            return length
        if (self.spoken() == self.temper["stamina"] - 1 and random.random() < 0.7
                and not self.revivals() and not self.asked_user()):
            return f"Тебе скоро надоест спорить. Если напишешь: {random.choice(USER_HOOKS).format(user=self.user)} {length}"
        spoken = [e["id"] for e in reversed(self.log) if e["k"] == "p"]
        moves = random.sample(MOVES, 3)
        if self.id not in spoken[:3]:
            moves[0] = random.choice(ENTRY_MOVES)
        aside = "" if user_just_wrote else f" Говори с остальными, к человеку по имени {self.user} сейчас не обращайся."
        return "Если напишешь, можно зайти так, если это к месту:\n" + "\n".join(f"- {m}" for m in moves) + f"\n{length}{aside}"


async def main() -> None:
    reader = asyncio.StreamReader(limit=1 << 22)
    loop = asyncio.get_running_loop()
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    agent = Agent(json.loads(await reader.readline()))

    async def listen() -> None:
        while line := await reader.readline():
            agent.on_event(json.loads(line))

    tasks = {asyncio.create_task(listen()), asyncio.create_task(agent.life())}
    done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for task in pending:
        task.cancel()
    for task in done:
        task.result()      # stdin closed: the bot is gone. An exception: the bot starts a new process


if __name__ == "__main__":
    asyncio.run(main())
