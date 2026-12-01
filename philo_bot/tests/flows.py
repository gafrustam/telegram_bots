"""The chat with real agent processes, a fake Telegram and a fake model: no network, no tokens. python tests/flows.py

Agents live here AGENT_SPEED times faster than people. The fake model is a local HTTP server, each scene gives it
a function from what an agent sees to what the agent answers.
"""
import asyncio, json, os, re, signal, sys, tempfile, time, types
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
SPEED = 40
os.environ.update(TELEGRAM_BOT_TOKEN="1:x", AGENT_SPEED=str(SPEED), AGENT_HOURS="0-24", GONKA_API_KEY="test",
                  NEWS_FEED="http://127.0.0.1:9/none")
os.environ["GONKA_API_BASE"] = "http://127.0.0.1:18765/v1"
import agent as A
import bot
import personas
from telegram.error import TimedOut

TMP = Path(tempfile.mkdtemp())
bot.STATE_FILE = TMP / "state.json"
bot.state.clear()      # never the real chat
bot.ACCESS_FILE = TMP / "access.json"; bot.access = bot.load_access()
personas.CATALOG_FILE = TMP / "catalog.json"     # never the real catalog: only the hand-written five are ready
for _pid in [p for p in personas.BUILTIN if p not in personas.HANDWRITTEN]:
    del personas.BUILTIN[_pid]
bot.journal = lambda t: None
bot.RATE_LIMIT = (10**6, 10.0)   # the test talks faster than any person
bot.RESPAWN_PAUSE = 0.2
sent = []; calls = []; typing = []
outbox = []; markups = {}; deleted = []      # (chat, message, text); message → its buttons


class FakeBot:
    n = 100; fail_next = False; username = "philo_test_bot"
    async def send_message(self, chat_id, text, **kw):
        if self.fail_next:
            self.fail_next = False
            raise TimedOut("lost")
        self.n += 1; sent.append((text, kw.get("disable_notification")))
        outbox.append((chat_id, self.n, text)); markups[self.n] = kw.get("reply_markup")
        return types.SimpleNamespace(message_id=self.n)
    async def edit_message_text(self, text, chat_id=None, message_id=None, reply_markup=None, **kw):
        outbox.append((chat_id, message_id, text)); markups[message_id] = reply_markup
    async def send_chat_action(self, *a): typing.append(time.time())
    async def delete_message(self, chat_id, msg_id): deleted.append(msg_id)
    async def set_my_commands(self, *a, **kw): pass
    async def delete_my_commands(self, *a, **kw): pass


def upd(text, uid=1, name="Рустам", msg_id=1):
    return types.SimpleNamespace(effective_user=types.SimpleNamespace(id=uid, first_name=name, username=None),
        effective_chat=types.SimpleNamespace(id=uid, type="private"), message=types.SimpleNamespace(text=text, message_id=msg_id))


def buttons(msg_id):
    """Texts and data of the buttons under a message."""
    markup = markups.get(msg_id)
    return [(b.text, b.callback_data) for row in (markup.inline_keyboard if markup else []) for b in row]


async def tap(b, uid, name, msg_id, data):
    """A button pressed; returns what the bot answered in the popup."""
    answers = []
    async def answer(text=None): answers.append(text)
    async def edit_message_text(text, reply_markup=None, **kw):
        outbox.append((uid, msg_id, text)); markups[msg_id] = reply_markup
    query = types.SimpleNamespace(data=data, answer=answer, edit_message_text=edit_message_text,
                                  message=types.SimpleNamespace(message_id=msg_id, chat=types.SimpleNamespace(id=uid), text=outbox_text(msg_id)))
    update = types.SimpleNamespace(callback_query=query, effective_user=types.SimpleNamespace(id=uid, first_name=name, username=None),
                                   effective_chat=types.SimpleNamespace(id=uid, type="private"))
    await (bot.handle_guest_button if data.startswith("ban:") else bot.handle_button)(update, types.SimpleNamespace(bot=b, args=[]))
    return answers


def outbox_text(msg_id):
    return next((t for _, m, t in reversed(outbox) if m == msg_id), "")


def labels(msg_id):
    return [t for t, d in buttons(msg_id) if d.startswith("pk:")]


def who_spoke():
    return [re.search(r"<b>(.+?)</b>", s[0])[1] for s in sent if "<b>" in s[0]]


def speaker(system):
    """Which persona this request came from."""
    for st in bot.state.values():
        for p in [*bot.BUILTIN.values(), *st.get("custom", {}).values()]:
            if f"Ты — {p['full']}" in system:
                return p["short"]
    return "?"


# ---------- the fake model ----------

script = {"f": lambda who, view: "МЫСЛЬ: скучно\nМОЛЧУ", "delay": 0.0, "delays": {}}
SPINOZA = ("FULL: Бенедикт Спиноза\nSHORT: Спиноза\nEMOJI: 🔭\nALIASES: спиноз, spinoza\nTEMPER: неторопливый\n"
           "RELATED: Рене Декарт, Готфрид Лейбниц, Альберт Эйнштейн\n---\n" + "Ты — Бенедикт Спиноза. " * 40)


def catalog_persona(full):
    """What the fake model writes for somebody from the catalog."""
    return (f"FULL: {full}\nSHORT: x\n---\nТы — {full}. " + "Убеждение. " * 120
            + "\n\nВо что веришь:\n- одно\n\nС кем спорить: с ними.\n\nГолос: свой.\n\nВ чате: по-разному.")


async def model_server(reader, writer):
    try:
        head = await reader.readuntil(b"\r\n\r\n")
        length = int(re.search(rb"content-length: (\d+)", head, re.I)[1])
        request = json.loads(await reader.readexactly(length))
        system, view = request["messages"][0]["content"], request["messages"][-1]["content"]
        who = speaker(system)
        calls.append((who, view))
        await asyncio.sleep(script["delays"].get(who, script["delay"]))
        answer = script["f"](who, view)
        if answer == "saturated":
            answer = "overloaded" if request["model"] == bot.gonka.MODEL else "МЫСЛЬ: да\nПИШУ\nОтвечает запасная модель."
        if answer is None:
            body, status = b"{}", b"502 Bad Gateway"
        elif answer == "busy":
            body, status = b'{"error":{"message":"too many concurrent requests for this account"}}', b"429 Too Many Requests"
        elif answer == "overloaded":
            body, status = b'{"error":{"message":"Upstream capacity is currently saturated."}}', b"429 Too Many Requests"
        else:
            body = json.dumps({"choices": [{"message": {"content": answer}}], "usage": {"total_tokens": 1000}}).encode()
            status = b"200 OK"
        writer.write(b"HTTP/1.1 " + status + b"\r\ncontent-type: application/json\r\nconnection: close\r\ncontent-length: "
                     + str(len(body)).encode() + b"\r\n\r\n" + body)
        await writer.drain()
    except (asyncio.IncompleteReadError, ConnectionError):
        pass
    finally:
        writer.close()


async def until(check, seconds=8.0, what=""):
    end = time.time() + seconds
    while time.time() < end:
        if check():
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"timed out: {what or check}\nsent: {sent}\ncalls: {[(c[0], c[1][-200:]) for c in calls[-6:]]}")


async def settled(room, quiet=1.0):
    """Nothing has happened in the chat or at the model for a while."""
    last = (-1, -1); since = time.time()
    while time.time() - since < quiet:
        now = (len(sent), len(calls))
        if now != last:
            last, since = now, time.time()
        await asyncio.sleep(0.02)


def unit_tests():
    p = bot.BUILTIN["kant"]
    assert A.clean_reply("Кант: Да.", p) == "Да."
    assert A.clean_reply("**Иммануил Кант:** Да.", p) == "Да."
    assert A.clean_reply("«Да.»", p) == "Да."
    for bad in ("", "这是中文"):
        try: A.clean_reply(bad, p); assert False
        except ValueError: pass
    assert len(A.clean_reply("Слово. " * 400, p)) <= A.MAX_REPLY
    assert bot.gonka.THINK_RE.sub("", "<think>x\ny</think>\n\nОтвет").strip() == "Ответ"

    d = A.parse_decision("МЫСЛЬ: задело\nПИШУ\nКант: Нет, не так.\nВторая строка.", p)
    assert d == A.Decision("ПИШУ", "Нет, не так.\nВторая строка.", 0, "задело"), d
    assert A.parse_decision("МЫСЛЬ: посмотрю\nЖДУ 40", p) == A.Decision("ЖДУ", "", 40, "посмотрю")
    assert A.parse_decision("ЖДУ 9000", p).wait == A.WAIT_RANGE[1]
    assert A.parse_decision("ЖДУ 1", p).wait == A.WAIT_RANGE[0]
    assert A.parse_decision("ЖДУ немного", p).wait == 30
    assert A.parse_decision("МЫСЛЬ: нечего\n**МОЛЧУ**", p).kind == "МОЛЧУ"
    assert A.parse_decision("Подумаю вслух.\nМЫСЛЬ: да\nПИШУ: сразу текст", p).text == "сразу текст"
    assert A.parse_decision("МЫСЛЬ: да\nПИШУ\nЯ МОЛЧУ, потому что\nМОЛЧУ — тоже ответ", p).kind == "ПИШУ"
    # the format line copied, or the decision run into the thought
    assert A.parse_decision("МЫСЛЬ: мяч у него\nПИШУ, ЖДУ 30 или МОЛЧУ: ЖДУ 30", p) == A.Decision("ЖДУ", "", 30, "мяч у него")
    assert A.parse_decision("МЫСЛЬ: он закрыл разговор. МОЛЧУ", p).kind == "МОЛЧУ"
    assert A.parse_decision("МЫСЛЬ: посмотрю, что будет, ЖДУ 60", p) == A.Decision("ЖДУ", "", 60, "посмотрю, что будет, ЖДУ 60")
    for bad in ("Просто реплика без решения", "МЫСЛЬ: да\nПИШУ\n"):
        try: A.parse_decision(bad, p); assert False, bad
        except ValueError: pass

    # names
    st = bot.chat_state(1)
    for q, pid in [("Канта", "kant"), ("нитше", "nietzsche"), ("Ницше", "nietzsche"), ("Сартром", "sartre"), ("Платона", "plato"),
                   ("Эрик Берн", "berne"), ("Христа", "jesus"), ("Достоевского", "dostoevsky"), ("Марка Аврелия", "aurelius"),
                   ("Дали", "dali"), ("Спинозу", None), ("сократить", None)]:
        assert bot.find_persona(st, q) == pid, q
    assert personas.mentions({"aliases": [personas.name_stem("Аня"), A.translit("Аня")]}, "Ане бы понравилось")
    assert not personas.mentions({"aliases": [personas.name_stem("Аня")]}, "анализ")
    # the catalog: everybody suggests three others from it, and anybody can be reached from the first five
    reach = set(personas.START)
    for pid, meta in personas.CATALOG.items():
        assert len(meta["related"]) == 3 and set(meta["related"]) <= set(personas.CATALOG) and pid not in meta["related"], pid
        assert meta["temper"] in personas.TEMPERS, pid
        reach |= set(meta["related"])
    assert reach == set(personas.CATALOG) and set(personas.START) <= set(personas.HANDWRITTEN)
    assert len(f"pk:{bot.item_key('+' + 'Я' * 40)}".encode()) <= 64
    assert bot.fits(["🚬 Сартр", "🎭 Берн", "⚡️ Ницше"]) and not bot.fits(["🕯 Достоевский", "🐩 Шопенгауэр", "🎭 Берн"])
    assert bot.looks_like_names(st, "Сартр и Берн") and bot.looks_like_names(st, "Хемингуэй")
    assert not any(bot.looks_like_names(st, t) for t in ("привет", "Сартр, что ты думаешь о любви?", "давайте поговорим о свободе воли"))
    assert bot.split_names("Платона, Канта и Симону де Бовуар") == ["Платона", "Канта", "Симону де Бовуар"]
    assert personas.stem("Аристотель") == "аристотел" and personas.stem("Камю") == "камю" and personas.stem("Достоевский") == "достоевск"
    assert bot.format_message(p, "a < b & c").endswith("a &lt; b &amp; c")

    # a person's facts come from the conversation alone
    def person(entries, **kw):
        hello = dict(id="kant", persona=p, people=["Кант", "Ницше"], user="Рустам", auto=True, joined=False, log=entries)
        return A.Agent({**hello, **kw})
    now = time.time()
    u = lambda t, ago=0: {"k": "u", "id": None, "name": "Рустам", "t": t, "ts": now - ago / SPEED}
    me = lambda t="x", ago=0, **kw: {"k": "p", "id": "kant", "name": "Кант", "t": t, "ts": now - ago / SPEED, **kw}
    him = lambda t="x", ago=0, **kw: {"k": "p", "id": "nietzsche", "name": "Ницше", "t": t, "ts": now - ago / SPEED, **kw}
    a = person([u("вопрос?", 10)])
    assert a.waiting_user() and a.unread(), "a question left from before a restart is read again"
    assert not person([u("ок", 10)]).waiting_user(), "«ок» doesn't need an answer"
    assert person([u("Кант", 10)]).waiting_user(), "being called by name does"
    assert not person([u("вопрос?", A.ANSWER_WINDOW + 5)]).waiting_user()
    assert not person([u("вопрос?"), him()]).waiting_user()
    assert person([u("q?"), me(), him(), me(), him(), me()]).spoken() == 3
    assert person([u("q?"), me(), him(), me(o=1), him()]).spoken() == 1, "a revived talk starts the count over"
    tired = person([u("q?"), me(), him(), me(), him(), me(), him()])
    assert not tired.may_speak() and person([u("q?"), me(), him()]).may_speak()
    assert person([me(), him()]).revivals() == A.AUTO_LIMIT, "nobody has asked them for anything"
    assert person([u("q?"), him(o=1), me(), him(o=1)]).revivals() == 2
    assert not person([u("q?"), him(o=1), him(o=1), me("z", 9000)]).may_speak(), "no third revival"
    assert person([u("q?"), him(o=1), me("z", 9000)]).may_speak()
    assert not person([u("q?"), me("z", 9000)], auto=False).may_speak(), "switched off in the menu"
    assert person([u("ок", 9000)]).reviving() and not person([u("вопрос?", 200)]).reviving() and not person([u("q?"), me("z", 9)]).reviving()
    assert person([u("Ницше, ты тут?")]).meant_for_others("Ницше, ты тут?") == ["Ницше"]
    assert person([u("x")]).meant_for_others("Кант и Ницше, вы тут?") == [] and person([u("x")]).meant_for_others("что думаете?") == []
    view = person([u("Ницше, ты тут?")]).view(A.NEW, None, 0, [])
    assert "обращено не к тебе, а вот к кому: Ницше" in view and "Тебя только что назвали" not in view
    view = person([u("q?"), him("мысль")]).view(A.NEW, None, 1, [])
    assert "сейчас не обращайся" in view
    view = person([u("q?", 60), him("мысль", 30), u("а ещё?")]).view(A.NEW, None, 2, [])
    assert "сейчас не обращайся" not in view
    # «ок», «спасибо» close the talk: nobody talks on about it, the next silence is a long one
    assert all(A.closing(t) for t in ("ок", "Ок, спасибо!", "спасибо большое", "понятно", "👍", "всем пока", "Спасибо, всё"))
    assert not any(A.closing(t) for t in ("ок, а почему?", "спасибо, но я не согласен", "Кант", "продолжайте"))
    assert person([u("q?"), me(), him(), u("спасибо")]).closed() and not person([u("q?"), me(), him(), u("спасибо")]).may_speak()
    assert not person([u("спасибо"), him(o=1)]).closed(), "a talk revived later is a new one"
    assert person([u("спасибо", 9000)]).may_speak(), "after hours they may start a new talk"
    # one question to the user at a time, from all of them together
    asked = person([u("q?", 60), him("Рустам, а ты бы бросил?")])
    assert asked.asked_user() and asked.pointless("Рустам, ну так что?") and not asked.pointless("Ницше, ты не прав.")
    assert "уже спросил человека по имени Рустам" in asked.view(A.NEW, None, 1, [])
    assert person([u("q?")]).to_user("Rustam, ты где?"), "the user's name in Latin letters too"
    # talk about the talk and about the user's silence doesn't go out; an answer to the user may be about anything
    away = person([u("q?", 3600), him("мысль")])
    for meta in ("Рустам молчит — это тоже ответ.", "Мы тут уже час спорим.", "Кант, он закрыл чат, ты допрашиваешь пустоту.",
                 "Rustam уже ушёл, закончим без него."):
        assert away.pointless(meta), meta
    assert not away.pointless("Свобода начинается с отказа.") and not away.pointless("Курьер бежит по кругу смен.")
    assert not person([u("Почему вы молчите?")]).pointless("Рустам, мы не молчим, мы думали.")
    # silence is not a subject: they aren't told how long it has been quiet or how long the user hasn't written
    view = person([u("q?", 9000), him("мысль", 8000)]).view(A.LULL, None, 2, [])
    assert "тихо уже" not in view and "прошло реплик" not in view and "давно тихо" in view
    # waiting for the user's answer is short, however long the model says
    a = person([u("вопрос?")]); a.plan(A.Decision("ЖДУ", wait=180))
    assert (a.alarm[0] - time.monotonic()) * SPEED <= A.ANSWER_PAUSE[1] + 1
    # night
    assert A.in_daytime(5) == 5
    old = A.AUTO_HOURS
    A.AUTO_HOURS = range(0, 0)
    A.AUTO_HOURS = range(9, 23)
    for hour in range(24):
        class Clock(A.datetime):
            @classmethod
            def now(cls, tz=None): return A.datetime(2026, 11, 7, hour, 30, tzinfo=tz)
        A.datetime, keep = Clock, A.datetime
        delay = A.in_daytime(60)
        assert (keep(2026, 11, 7, hour, 30, tzinfo=A.TZ) + A.timedelta(seconds=delay)).hour in range(9, 23), hour
        assert delay == 60 or hour >= 22 or hour < 9
        A.datetime = keep
    A.AUTO_HOURS = old
    assert A.words(40) == "40 с" and A.words(600) == "10 мин" and A.words(20000) == "6 ч"
    assert bot.parse_persona("FULL: Платон\nSHORT: Платон\nEMOJI: 🏛\nALIASES: платон\nTEMPER: Неторопливый.\n---\n" + "Ты — Платон. " * 40)["temper"] == "неторопливый"
    assert bot.parse_persona("FULL: Платон\nRELATED: Сократ, «Аристотель», Диоген.\n---\n" + "Ты — Платон. " * 40)["related"] == ["Сократ", "Аристотель", "Диоген"]
    # a persona written before the catalog had the same person becomes the catalog one, with its lines
    old = {"participants": ["c1", "kant"], "custom": {"c1": {"full": "Иисус из Назарета", "short": "Иисус", "emoji": "✝️", "aliases": ["иисус"], "prompt": "x"}},
           "log": [{"k": "p", "id": "c1", "name": "Иисус", "t": "Мир вам.", "ts": 1}], "recs": ["c1"], "picked": None}
    bot.merge_duplicates(old)
    assert old["participants"] == ["jesus", "kant"] and old["log"][0]["id"] == "jesus" and not old["custom"] and old["recs"] == ["jesus"]
    # invitations: one person each, and not after a week
    bot.PUBLIC, bot.ALLOWED_IDS, bot.ADMIN_ID = False, {1}, 1
    code = bot.make_invite()
    guest = types.SimpleNamespace(id=77, first_name="Гость")
    assert bot.use_invite(code, guest) and not bot.use_invite(code, types.SimpleNamespace(id=78, first_name="Ещё"))
    assert bot.allowed(77) and not bot.allowed(78)
    stale = bot.make_invite(); bot.access["invites"][stale] -= bot.INVITE_DAYS * 86400 + 1
    assert not bot.use_invite(stale, types.SimpleNamespace(id=79, first_name="Поздно"))
    bot.access["users"].clear(); bot.access["invites"].clear()
    assert bot.parse_persona("FULL: Платон\n---\n" + "Ты — Платон. " * 40)["temper"] == "обычный"


def env_of(pid):
    return dict(x.split("=", 1) for x in Path(f"/proc/{pid}/environ").read_text().split("\0") if "=" in x)


async def main():
    unit_tests()
    server = await asyncio.start_server(model_server, "127.0.0.1", 18765)
    real_is_allowed = bot.is_allowed
    bot.is_allowed = lambda u: True
    b = FakeBot(); ctx = types.SimpleNamespace(bot=b, args=[])
    st = bot.chat_state(1)
    st["participants"], st["welcome"] = ["sartre", "nietzsche", "kant"], False
    room = bot.room_of(b, 1)
    silent = lambda who, view: "МЫСЛЬ: нечего сказать\nМОЛЧУ"

    # every participant is a process of its own, and none of them knows the Telegram token
    await bot.sync_agents(room)
    pids = [p.pid for p in room.agents.values()]
    assert len(pids) == 3 and len(set(pids)) == 3 and os.getpid() not in pids
    assert "TELEGRAM_BOT_TOKEN" not in env_of(pids[0]) and env_of(pids[0])["GONKA_API_KEY"] == "test"

    # nobody is picked: everybody hears a message and decides; here only the one who was named writes
    script["f"] = lambda who, view: "МЫСЛЬ: меня спросили\nПИШУ\nДа, я тут." if who == "Кант" else silent(who, view)
    await bot.handle_message(upd("Кант, ты тут?"), ctx)
    await until(lambda: len(sent) == 1, what="Кант answers")
    await settled(room)
    assert who_spoke() == ["Иммануил Кант"] and sent[0][1] is False, sent
    assert {c[0] for c in calls} >= {"Кант", "Ницше", "Сартр"}, "all of them looked at the chat"
    kant_saw = next(c[1] for c in calls if c[0] == "Кант")
    assert "Тебя только что назвали по имени" in kant_saw and "Кант, ты тут?" in kant_saw
    assert st["log"][-1]["ts"] and st["log"][-1]["k"] == "p"

    # the others see the chat with times and with their own lines marked, and what is new
    sent.clear(); calls.clear()
    script["f"] = lambda who, view: "МЫСЛЬ: скажу\nПИШУ\nРеплика Сартра." if who == "Сартр" else silent(who, view)
    await bot.handle_message(upd("а вы что думаете про это?"), ctx)
    await until(lambda: len(sent) == 1)
    await settled(room)
    view = next(c[1] for c in reversed(calls) if c[0] == "Кант")
    assert re.search(r"\d\d:\d\d Ты: Да, я тут\.", view), view
    assert re.search(r"\d\d:\d\d Сартр: Реплика Сартра\.", view), view
    assert "— дальше то, чего ты ещё не читал —\n" in view

    # they may all write at once: no queue
    sent.clear(); calls.clear()
    script["f"] = lambda who, view: f"МЫСЛЬ: да\nПИШУ\nМой ответ, {who}."
    script["delay"] = 0.05
    await bot.handle_message(upd("Что вы все думаете про школу?"), ctx)
    await until(lambda: len(set(who_spoke())) == 3, what="everybody writes")
    script["f"] = silent
    await settled(room)
    assert sent[0][1] is False and all(s[1] is True for s in sent[1:]), "only the first answer may buzz"
    script["delay"] = 0

    # whoever sees the chat move on while typing thinks again, and may drop the draft
    sent.clear(); calls.clear()
    def answer(who, view):
        if "Ты уже набрал" in view:
            return "МЫСЛЬ: уже сказали\nМОЛЧУ"
        if who == "Ницше":
            return "МЫСЛЬ: сразу\nПИШУ\nКороткий ответ."
        return "МЫСЛЬ: да\nПИШУ\n" + "Длинная реплика. " * 30 if who == "Кант" else "МЫСЛЬ: нет\nМОЛЧУ"
    script["f"] = answer
    script["delays"] = {"Кант": 1.0, "Ницше": 0.5}     # Кант starts thinking first and is overtaken
    await bot.handle_message(upd("Как думаете, это правда?"), ctx)
    await until(lambda: any("Ты уже набрал" in c[1] for c in calls), what="a draft reconsidered")
    script["delays"] = {}
    await settled(room)
    assert who_spoke().count("Иммануил Кант") == 0, sent
    assert who_spoke().count("Фридрих Ницше") == 1

    # ЖДУ: nothing new, so the agent looks again after the pause it named
    sent.clear(); calls.clear()
    def answer(who, view):
        if who != "Кант":
            return silent(who, view)
        return "МЫСЛЬ: созрело\nПИШУ\nПодумал и отвечаю." if "Ты решил подождать" in view else "МЫСЛЬ: подумаю\nЖДУ 12"
    script["f"] = answer
    t = time.time()
    await bot.handle_message(upd("Сложный вопрос про свободу, что скажете?"), ctx)
    await until(lambda: len(sent) == 1)
    assert sent[0][0].endswith("Подумал и отвечаю."), sent
    assert time.time() - t >= 12 / SPEED
    await settled(room)

    # the user is not left alone: all silent, they look again, and at last somebody answers
    sent.clear(); calls.clear()
    def answer(who, view):
        return "МЫСЛЬ: неудобно\nПИШУ\nЛадно, отвечу." if "ответь сейчас" in view else silent(who, view)
    script["f"] = answer
    await bot.handle_message(upd("Почему никто мне не отвечает?"), ctx)
    await until(lambda: sent, what="an answer after silence")
    assert sum("Посмотри на него ещё раз" in c[1] for c in calls) >= 1
    script["f"] = silent
    await settled(room)
    # …but «ок» may stay without an answer
    sent.clear(); calls.clear()
    await bot.handle_message(upd("ок"), ctx)
    await settled(room, 2.5)
    assert not sent and not calls, "after «ок» nobody even thinks about writing"

    # a talk without the user dies of tiredness, not of a counter of rounds; the user brings it back
    sent.clear(); calls.clear()
    script["f"] = lambda who, view: f"МЫСЛЬ: да\nПИШУ\nЕщё мысль от {who}."
    st["auto"] = False; bot.broadcast(room, {"type": "auto", "on": False})
    await bot.handle_message(upd("Спорьте сколько хотите об этом?"), ctx)
    await settled(room, 2.5)
    limit = sum(personas.TEMPERS[bot.BUILTIN[p]["temper"]]["stamina"] for p in st["participants"])
    assert 3 <= len(sent) <= limit, (len(sent), limit)
    assert all(who_spoke().count(bot.BUILTIN[p]["full"]) <= personas.TEMPERS[bot.BUILTIN[p]["temper"]]["stamina"] for p in st["participants"]), who_spoke()
    n = len(calls); await asyncio.sleep(1.5)
    assert len(calls) == n, "tired agents don't spend tokens"
    sent.clear()
    await bot.handle_message(upd("Нет, продолжайте об этом?"), ctx)
    await until(lambda: len(sent) >= 2, what="the user brings the talk back")
    script["f"] = silent
    await settled(room)

    # one question to the user at a time: whoever comes second keeps quiet; talk about the talk never goes out
    sent.clear(); calls.clear()
    def answer(who, view):
        if who == "Кант":
            return "МЫСЛЬ: спрошу\nПИШУ\nРустам, а вы сами как поступили бы?"
        if who == "Ницше":
            return "МЫСЛЬ: тоже спрошу\nПИШУ\nРустам, ну так что ты выберешь?"
        return "МЫСЛЬ: надоело\nПИШУ\nМы тут уже час спорим, а толку нет."
    script["f"] = answer
    script["delays"] = {"Ницше": 0.4, "Сартр": 0.4}
    await bot.handle_message(upd("Интересно, а вы бы что выбрали на моём месте"), ctx)
    await until(lambda: sent, what="the first question")
    await settled(room, 2)
    script["delays"] = {}; script["f"] = silent
    texts = [s[0] for s in sent]
    assert sum("Рустам" in t for t in texts) == 1 and not any("час спорим" in t for t in texts), texts

    # a user message interrupts whatever is being thought about the old one
    sent.clear(); calls.clear()
    script["f"] = lambda who, view: "МЫСЛЬ: да\nПИШУ\nОтвечаю про второе." if "второе" in view else "МЫСЛЬ: да\nПИШУ\nОтвечаю про первое."
    script["delay"] = 0.6
    await bot.handle_message(upd("первое сообщение от меня"), ctx)
    await until(lambda: len(calls) >= 1, what="thinking started")
    await bot.handle_message(upd("второе сообщение от меня"), ctx)
    await until(lambda: sent, what="an answer")
    assert sent[0][0].endswith("Отвечаю про второе."), sent
    script["delay"] = 0; script["f"] = silent
    await settled(room)
    assert not any("первое." in s[0] for s in sent), sent

    # typing is shown while the user waits, and stops
    await until(lambda: not room.typing, what="typing stops")
    assert typing and bot.running_tasks == 0

    # model failure: one notice, and only when nobody at all could answer
    sent.clear()
    script["f"] = lambda who, view: None
    await bot.handle_message(upd("ау, вы здесь или нет?"), ctx)
    await until(lambda: sent, 15, "a notice")
    assert [s[0] for s in sent] == ["⚠️ Гонка не отвечает, напиши ещё раз"], sent
    script["f"] = lambda who, view: "МЫСЛЬ: да\nПИШУ\nСнова здесь." if who == "Кант" else silent(who, view)
    sent.clear()
    await bot.handle_message(upd("а теперь вы здесь?"), ctx)
    await until(lambda: sent, 15)
    assert sent[0][0].endswith("Снова здесь.") and not any("⚠️" in s[0] for s in sent)
    script["f"] = silent
    await settled(room)
    # one agent that can't think doesn't bother the user: the others are there
    sent.clear()
    script["f"] = lambda who, view: None if who == "Сартр" else ("МЫСЛЬ: да\nПИШУ\nЯ отвечу." if who == "Кант" else "МЫСЛЬ: нет\nМОЛЧУ")
    await bot.handle_message(upd("один из вас сломался?"), ctx)
    await until(lambda: sent, 15)
    script["f"] = silent
    await settled(room, 2)
    assert not any("⚠️" in s[0] for s in sent), sent

    # too many requests at a time: an agent keeps trying and it doesn't count as a failure
    sent.clear(); calls.clear()
    tries = {"n": 0}
    def answer(who, view):
        if who != "Кант":
            return silent(who, view)
        tries["n"] += 1
        return "busy" if tries["n"] <= 4 else "МЫСЛЬ: да\nПИШУ\nДождался очереди."
    script["f"] = answer
    await bot.handle_message(upd("Кант, ты дождёшься очереди?"), ctx)
    await until(lambda: sent, 30, "an answer after 429")
    assert sent[0][0].endswith("Дождался очереди.") and tries["n"] == 5, (sent, tries)
    script["f"] = silent
    await settled(room)

    # the model itself is overloaded: waiting is no use, another model answers
    sent.clear()
    script["f"] = lambda who, view: "saturated" if who == "Кант" else silent(who, view)
    await bot.handle_message(upd("Кант, ответишь другой моделью?"), ctx)
    await until(lambda: sent, 15, "the fallback model")
    assert sent[0][0].endswith("Отвечает запасная модель."), sent
    script["f"] = silent
    await settled(room)

    # Telegram loses a message: it is taken out of the log, nobody remembers it, the chat goes on
    sent.clear(); calls.clear(); b.fail_next = True
    script["f"] = lambda who, view: "МЫСЛЬ: да\nПИШУ\nПотерянная реплика." if who == "Кант" and "Потерянная" not in view else silent(who, view)
    n = len(st["log"])
    await bot.handle_message(upd("это сообщение потеряется у Канта?"), ctx)
    await until(lambda: not b.fail_next, what="a send attempt")
    await until(lambda: len(st["log"]) == n + 1 and st["log"][-1]["k"] == "u", what="the entry is gone")
    await until(lambda: sent, what="the message comes again after a nudge")
    script["f"] = silent
    await settled(room)

    # an agent that dies comes back, with the conversation
    sent.clear(); calls.clear()
    proc = room.agents["nietzsche"]; proc.send_signal(signal.SIGKILL)
    await until(lambda: "nietzsche" in room.agents and room.agents["nietzsche"] is not proc, what="respawn")
    script["f"] = lambda who, view: "МЫСЛЬ: да\nПИШУ\nЯ снова тут." if who == "Ницше" and "потеряется" in view else silent(who, view)
    await bot.handle_message(upd("Ницше, ты живой?"), ctx)
    await until(lambda: sent, what="the new process answers and remembers")
    script["f"] = silent
    await settled(room)

    # a broken agent process doesn't hurt the bot
    bad = await asyncio.create_subprocess_exec(sys.executable, "-c", "print('garbage', flush=True)", stdout=asyncio.subprocess.PIPE)
    await bot.listen(room, "ghost", bad)

    # remove by a phrase: the process is gone and doesn't come back; remove an absent one = an ordinary message
    sent.clear(); kant = room.agents["kant"]
    await bot.handle_message(upd("убери Канта"), ctx)
    assert "kant" not in st["participants"] and "kant" not in room.agents and "не в чате" in sent[0][0]
    await until(lambda: kant.returncode is not None, what="the process stops")
    await settled(room, 0.5)
    assert "kant" not in room.agents
    sent.clear()
    await bot.handle_message(upd("убери свой пафос"), ctx)
    assert all("не в чате" not in s[0] for s in sent) and st["log"][-1]["k"] == "u"
    await settled(room)

    # add a built-in back: no model call for a persona, a process, and he greets by himself
    sent.clear(); calls.clear()
    script["f"] = lambda who, view: "МЫСЛЬ: привет\nПИШУ\nДобрый день." if "Тебя только что позвали" in view else silent(who, view)
    await bot.handle_message(upd("позови Канта"), ctx)
    assert "kant" in st["participants"] and "kant" in room.agents and "в чате" in sent[0][0]
    await until(lambda: any("Добрый день" in s[0] for s in sent), what="a greeting")
    await settled(room)

    # a new persona; the phrase that is not a person falls through to the agents
    script["f"] = lambda who, view: (SPINOZA if "Кого добавить" in view else "МЫСЛЬ: привет\nПИШУ\nРад всем." if "Тебя только что позвали" in view else silent(who, view))
    await bot.handle_message(upd("добавь Спинозу"), ctx)
    await until(lambda: any("Рад всем" in s[0] for s in sent), what="Спиноза greets")
    custom = next(x for x in st["participants"] if bot.persona_of(st, x)["short"] == "Спиноза")
    assert custom in room.agents and bot.persona_of(st, custom)["temper"] == "неторопливый"
    assert bot.find_persona(st, "Спинозой") == custom
    assert st["recs"][st["recs"].index(custom) + 1:][:3] == ["+Рене Декарт", "+Готфрид Лейбниц", "einstein"], st["recs"]
    script["f"] = lambda who, view: "НЕТ" if "Кого добавить" in view else silent(who, view)
    await bot.handle_message(upd("добавь немного юмора"), ctx)
    assert st["log"][-1]["k"] == "u"
    await settled(room)
    await bot.remove_person(b, 1, custom)
    await settled(room, 0.3)

    # /debate: a user message like any other; without a topic they choose one themselves
    sent.clear(); calls.clear(); ctx.args = ["нужна", "ли", "школа"]
    script["f"] = lambda who, view: "МЫСЛЬ: да\nПИШУ\nМысль про школу." if who == "Сартр" and "школа" in view else silent(who, view)
    await bot.handle_debate(upd("/debate"), ctx)
    await until(lambda: len(sent) == 2, what="a debate")
    assert sent[0][0] == "🗣 нужна ли школа" and st["log"][-2]["t"] == "Поспорьте вот о чём: нужна ли школа"
    script["f"] = silent
    await settled(room)
    sent.clear(); ctx.args = []
    script["f"] = lambda who, view: "МЫСЛЬ: да\nПИШУ\nЕсть тема." if who == "Сартр" and "тему выберите сами" in view else silent(who, view)
    await bot.handle_debate(upd("/debate"), ctx)
    await until(lambda: sent, what="a debate with no topic")
    script["f"] = silent
    await settled(room)

    # a long silence: each may break it on its own; nobody is chosen, the first who wants to does
    st["auto"] = True; bot.broadcast(room, {"type": "auto", "on": True})
    sent.clear(); calls.clear()
    script["f"] = lambda who, view: "МЫСЛЬ: не отпускает\nПИШУ\nА всё-таки." if "В чате давно тихо" in view else silent(who, view)
    await until(lambda: sent, 40, "a silence broken")
    assert all(s[1] is True for s in sent), "nobody asked for this, no sound"
    assert any(e.get("o") for e in st["log"]), st["log"][-3:]
    script["f"] = silent
    await settled(room, 0.5)

    # an answer that comes only after a long silence is not an answer: no sound either
    await bot.handle_message(upd("ок"), ctx)
    await settled(room, 0.5)
    sent.clear()
    await bot.publish(room, "sartre", {"text": "А всё-таки.", "opener": True})
    assert sent[-1][1] is True and st["log"][-1]["o"] == 1, sent
    await settled(room, 0.5)

    # /reset: everybody forgets at once
    sent.clear(); calls.clear()
    await bot.handle_reset(upd("/reset"), ctx)
    assert st["log"] == [] and [s[0] for s in sent] == ["🧹 Разговор забыт"]
    await settled(room, 0.5)
    assert not calls, "nobody writes into an empty chat by himself"
    script["f"] = lambda who, view: "МЫСЛЬ: да\nПИШУ\nС чистого листа." if who == "Кант" else silent(who, view)
    await bot.handle_message(upd("начнём сначала, что скажете?"), ctx)
    await until(lambda: len(sent) >= 2)
    assert "потеряется" not in next(c[1] for c in calls if c[0] == "Кант")
    script["f"] = silent
    await settled(room)

    # nobody left: a message opens the menu, no processes
    for pid in list(st["participants"]):
        await bot.remove_person(b, 1, pid)
    assert not room.agents
    sent.clear()
    await bot.handle_message(upd("есть кто?"), ctx)
    assert sent and sent[-1][0].startswith("👥")

    # ---------- other users: invited by a link, welcomed by a menu, with people and agents of their own ----------
    bot.is_allowed = real_is_allowed
    bot.PUBLIC, bot.ALLOWED_IDS, bot.ADMIN_ID = False, {1}, 1
    script["f"] = silent
    await bot.close_menu(b, 1)
    st["participants"] = ["sartre"]          # the same persona in two chats is two agents
    await bot.sync_agents(room)
    sartre_1 = room.agents["sartre"]
    new_ctx = lambda *args: types.SimpleNamespace(bot=b, args=list(args))

    # a stranger gets nothing at all
    outbox.clear()
    await bot.handle_message(upd("привет", uid=2, name="Аня"), new_ctx())
    await bot.handle_start(upd("/start", uid=2, name="Аня"), new_ctx("wrongcode"))
    assert not outbox and "2" not in bot.state
    # the owner makes a link, and it lets one person in
    await bot.handle_invite(upd("/invite"), ctx)
    code = re.search(r"https://t\.me/philo_test_bot\?start=(\S+)", outbox[-1][2])[1]
    outbox.clear()
    await bot.handle_start(upd("/start", uid=2, name="Аня"), new_ctx(code))
    assert any(c == 1 and t == "👤 Аня теперь в боте" for c, _, t in outbox), outbox
    st2 = bot.state["2"]
    menu = st2["menu_msg"]
    assert outbox_text(menu).startswith("👋 Привет, Аня!") and outbox_text(menu).endswith("Кого позовём?")
    assert labels(menu) == ["🚬 Сартр", "🎭 Берн", "⚡️ Ницше", "🕰 Кант", "✝️ Иисус"], labels(menu)
    assert [t for t, d in buttons(menu) if not d.startswith("pk:")] == ["✍️ Свой вариант"], "no «Начать» before a pick"
    await bot.handle_start(upd("/start", uid=3, name="Чужой"), new_ctx(code))
    assert "3" not in bot.state, "the link works once"

    # each pick brings three more names right after it
    await tap(b, 2, "Аня", menu, "pk:sartre")
    assert labels(menu) == ["✅ Сартр", "🪨 Камю", "🖋 Бовуар", "🕯 Достоевский", "🎭 Берн", "⚡️ Ницше", "🕰 Кант", "✝️ Иисус"], labels(menu)
    assert "▶️ Начать" in [t for t, _ in buttons(menu)] and outbox_text(menu).endswith("👥 🚬 Сартр")
    await tap(b, 2, "Аня", menu, "pk:berne")
    assert labels(menu)[4:8] == ["✅ Берн", "🛋 Фрейд", "🌗 Юнг", "💞 Фромм"], labels(menu)
    # somebody from the catalog whose prompt is not written yet: ⏳ while the model writes it, then ticked
    script["f"] = lambda who, view: catalog_persona("Альбер Камю") if "Кого добавить: Альбер Камю" in view else silent(who, view)
    await tap(b, 2, "Аня", menu, "pk:camus")
    assert "⏳ Камю" in labels(menu), labels(menu)
    await until(lambda: "✅ Камю" in labels(menu), what="Камю written")
    assert labels(menu)[1:5] == ["✅ Камю", "🪲 Кафка", "🌧 Кьеркегор", "🛡 Марк Аврелий"], labels(menu)
    assert json.loads(personas.CATALOG_FILE.read_text())["camus"].startswith("Ты — Альбер Камю"), "written once for everybody"
    # untick one, «Начать»: one of them says hello, in her chat, to her
    await tap(b, 2, "Аня", menu, "pk:berne")
    script["f"] = lambda who, view: "МЫСЛЬ: привет\nПИШУ\nПривет, Аня! С чего начнём?" if "только что открыл этот чат" in view else silent(who, view)
    sent.clear(); calls.clear()
    await tap(b, 2, "Аня", menu, "done")
    room2 = bot.rooms[2]
    assert st2["participants"] == ["sartre", "camus"] and set(room2.agents) == {"sartre", "camus"}
    assert outbox_text(menu).startswith("👋 Привет, Аня!") and outbox_text(menu).endswith("👥 🚬 Сартр · 🪨 Камю") and not buttons(menu)
    await until(lambda: any("Привет, Аня!" in s[0] for s in sent), what="a greeting in her chat")
    await settled(room2)
    assert sum("только что открыл этот чат" in c[1] for c in calls) == 1, "one of them says hello"
    assert room2.agents["sartre"].pid != sartre_1.pid and room.agents["sartre"] is sartre_1, "two Sartres, a process each"
    # what is said in one chat stays there
    sent.clear(); calls.clear()
    script["f"] = lambda who, view: "МЫСЛЬ: да\nПИШУ\nОтвечаю Ане." if "это секрет Ани" in view and who == "Сартр" else silent(who, view)
    await bot.handle_message(upd("Сартр, это секрет Ани", uid=2, name="Аня"), new_ctx())
    await until(lambda: sent, what="her Sartre answers")
    await settled(room2)
    assert calls and not any("Рустам:" in c[1] for c in calls), "nobody from the first chat even looked"
    assert not any("секрет" in e["t"] for e in st["log"]) and st2["log"][-1]["t"] == "Отвечаю Ане."

    # «✍️ Свой вариант»: names written, not tapped; one who is not in the catalog is written for her chat alone
    await bot.handle_start(upd("/people", uid=2, name="Аня"), new_ctx())
    menu = st2["menu_msg"]
    assert outbox_text(menu) == "👥 🚬 Сартр · 🪨 Камю" and "▶️ Готово" not in [t for t, _ in buttons(menu)]
    assert "✅ Спорят сами" in [t for t, _ in buttons(menu)]
    await tap(b, 2, "Аня", menu, "other")
    assert outbox[-1][2] == "✍️ Кого позвать?" and st2["awaiting_add"]
    script["f"] = lambda who, view: SPINOZA if "Кого добавить: Спиноза" in view else silent(who, view)
    await bot.handle_message(upd("Иисус, Спиноза", uid=2, name="Аня", msg_id=555), new_ctx())
    assert 555 in deleted and not st2["awaiting_add"]
    menu = st2["menu_msg"]
    assert "✅ Иисус" in labels(menu) and "⏳ Спиноза" in labels(menu), labels(menu)
    await until(lambda: "✅ Спиноза" in labels(menu), what="Спиноза written for her")
    spinoza = next(k for k, v in st2["custom"].items() if v["short"] == "Спиноза")
    after = labels(menu)[labels(menu).index("✅ Спиноза") + 1:][:3]
    assert after == ["👤 Рене Декарт", "👤 Лейбниц", "🌌 Эйнштейн"], after
    # untick Камю, «Готово»: he leaves, the new ones come, one of them says hello
    await tap(b, 2, "Аня", menu, "pk:camus")
    assert "▶️ Готово" in [t for t, _ in buttons(menu)]
    camus = room2.agents["camus"]
    script["f"] = lambda who, view: "МЫСЛЬ: привет\nПИШУ\nЗдравствуй." if "Тебя только что позвали" in view else silent(who, view)
    sent.clear(); calls.clear()
    await tap(b, 2, "Аня", menu, "done")
    assert st2["participants"] == ["sartre", "jesus", spinoza] and set(room2.agents) == {"sartre", "jesus", spinoza}
    assert outbox_text(menu) == "👥 🚬 Сартр · ✝️ Иисус · 🔭 Спиноза"
    await until(lambda: camus.returncode is not None, what="Камю's process stops")
    await until(lambda: any("Здравствуй" in s[0] for s in sent), what="a hello")
    await settled(room2)
    assert sum("Тебя только что позвали" in c[1] for c in calls) == 1
    assert st2["log"][-2]["t"] == "В чате новые собеседники: Иисус, Спиноза" or any(e["t"].startswith("В чате новые") for e in st2["log"])

    # a newcomer who writes names instead of tapping, then simply talks: whoever is ticked comes in and answers
    await bot.handle_start(upd("/start", uid=3, name="Игорь"), new_ctx(bot.make_invite()))
    st3 = bot.state["3"]
    await bot.handle_message(upd("Ницше и Кант", uid=3, name="Игорь", msg_id=777), new_ctx())
    menu = st3["menu_msg"]
    assert labels(menu)[:5] == ["✅ Ницше", "🐩 Шопенгауэр", "🏺 Диоген", "🎩 Уайльд", "✅ Кант"], labels(menu)
    assert outbox_text(menu).startswith("👋 Привет, Игорь!") and 777 in deleted
    script["f"] = lambda who, view: "МЫСЛЬ: да\nПИШУ\nО свободе, конечно." if "О чём поговорим" in view and who == "Ницше" else silent(who, view)
    sent.clear()
    await bot.handle_message(upd("Привет! О чём поговорим?", uid=3, name="Игорь"), new_ctx())
    assert st3["participants"] == ["nietzsche", "kant"] and not st3["welcome"] and st3["log"][-1]["k"] == "u"
    await until(lambda: any("О свободе" in s[0] for s in sent), what="they answer the first message")
    await settled(bot.rooms[3])

    # Telegram loses an edit of the menu: a fresh menu shows what is ticked; «Кого позвать?» left unanswered goes with «Готово»
    await bot.handle_start(upd("/people", uid=3, name="Игорь"), new_ctx())
    menu = st3["menu_msg"]
    real_edit = b.edit_message_text
    async def lost(*a, **kw): raise TimedOut("lost")
    b.edit_message_text = lost
    await tap(b, 3, "Игорь", menu, "pk:sartre")
    b.edit_message_text = real_edit
    assert st3["menu_msg"] != menu and "✅ Сартр" in labels(st3["menu_msg"]) and menu in deleted
    menu = st3["menu_msg"]
    await tap(b, 3, "Игорь", menu, "pk:sartre")
    await tap(b, 3, "Игорь", menu, "other")
    ask = outbox[-1][1]
    await tap(b, 3, "Игорь", menu, "done")
    assert not st3["awaiting_add"] and ask in deleted and st3["participants"] == ["nietzsche", "kant"]
    assert (await tap(b, 3, "Игорь", menu, "pk:berne")) == ["Это сообщение устарело"]

    # the owner shuts the door: her agents stop, and she gets nothing any more
    outbox.clear()
    await bot.handle_invite(upd("/invite"), ctx)
    invitation = outbox[-1][1]
    assert ("❌ Аня", "ban:2") in buttons(invitation) and "👥 В боте: Аня, Игорь" in outbox[-1][2]
    assert (await tap(b, 1, "Рустам", invitation, "ban:2")) == ["⛔️ Аня больше не в боте"]
    assert not bot.allowed(2) and not room2.agents and "Аня" not in outbox_text(invitation) and "Игорь" in outbox_text(invitation)
    outbox.clear()
    await bot.handle_message(upd("ау", uid=2, name="Аня"), new_ctx())
    assert not outbox
    assert oct(bot.ACCESS_FILE.stat().st_mode)[-3:] == "600"

    assert not room.typing and bot.running_tasks == 0
    assert oct(bot.STATE_FILE.stat().st_mode)[-3:] == "600"
    await bot.on_shutdown(None)
    server.close()
    await bot.gonka.http.aclose()
    await asyncio.sleep(0.3)
    print("OK")

asyncio.run(main())
