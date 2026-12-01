"""The whole game with a perfect player, a weak one, reviews with time travel, reminders, stale buttons."""
import asyncio, json, random, sys
import fake
from fake import B, Player, content, db, game, travel

random.seed(7)


def check_sexes(pl, rnd, st):
    """One sex per level round; nothing on a question screen belongs to the other sex."""
    if not rnd:
        return
    people = db.get_people(st["people"], pl.uid)
    if rnd["kind"] == "level":
        assert len({p["sex"] for p in people.values()}) == 1, [(p["name"], p["sex"]) for p in people.values()]
        assert st["sex"] == next(iter(people.values()))["sex"]
    if st["phase"] != "quiz":
        return
    q = st["q"]
    p = db.get_person(q["pid"], pl.uid)
    if q["t"] == "face":
        shown = db.get_people(q["faces"], pl.uid)
        assert len(shown) == 4 and q["pid"] in shown, q["faces"]
        assert {x["sex"] for x in shown.values()} == {p["sex"]}, [(x["name"], x["sex"]) for x in shown.values()]
        assert len({x["face"] for x in shown.values()}) == 4
        assert len(pl.buttons()) == 4
    elif q["opts"].get("name") and q["steps"][q["step"]] == "name":
        pool = content.MALE if p["sex"] == "m" else content.FEMALE
        opts = q["opts"]["name"]
        assert len(opts) == 4 and all(o in pool for o in opts) and p["name"] in opts, (p["name"], opts)
        if rnd["kind"] == "level":       # the other options are people of the same round, as far as there are any
            round_names = {x["name"] for x in people.values()}
            assert sum(o in round_names for o in opts) == min(4, len(round_names)), (opts, round_names)


async def perfect():
    pl = Player(1001)
    await pl.command("/start")
    pl.check_clean()
    assert "Начать" in pl.buttons()[0][0] and "нейросетью" in pl.screen.text
    seen_lessons = []
    sexes = []
    for level in range(1, content.MAX_LEVEL + 1):
        assert pl.user["level"] == level
        await pl.tap_label("▶️")
        rnd, st = pl.state()
        assert rnd["level"] == level and len(st["people"]) == content.LEVELS[level - 1][0]
        if st["phase"] == "lesson":
            seen_lessons.append(level)

        async def on_step(pl, rnd, st):
            pl.check_clean()
            check_sexes(pl, rnd, st)
            s = pl.screen
            if st["phase"] in ("learn", "quiz", "fix"):
                assert s.kind == "photo"
            if st["phase"] == "quiz":
                q = st["q"]; p = db.get_person(q["pid"], pl.uid)
                # the screen of a question never gives the answer away
                if q["t"] == "name":
                    opts = " ".join(b[0] for b in pl.buttons())
                    step = q["steps"][q["step"]]
                    if not q["opts"].get("name") or step == "job":
                        assert p["name"] not in s.text and p["name"] not in opts, (s.text, opts)
                    if p["surname"]:
                        assert p["surname"] not in s.text
        await pl.play_round(1.0, on_step)
        pl.check_clean()
        res = json.loads(db.get_round(pl.user["view_arg"], pl.uid)["result"])
        assert res["passed"] and res["stars"] == 3 and res["share"] == 1.0, res
        assert pl.user["level"] == level + 1
        assert "⭐⭐⭐" in pl.screen.text, pl.screen.text
        sexes.append(json.loads(db.get_round(pl.user["view_arg"], pl.uid)["state"])["sex"])
        print(f"  level {level:2d} {sexes[-1]}: {pl.screen.text.splitlines()[0]} | {pl.screen.text.splitlines()[-1]}")
    assert seen_lessons == sorted(content.LESSONS), seen_lessons
    assert all(a != b for a, b in zip(sexes, sexes[1:])), sexes          # men and women by turns
    assert "Все уровни пройдены" in pl.screen.text
    # after the last level the game goes on with the last level
    await pl.tap_label("▶️")
    rnd, st = pl.state()
    assert rnd["level"] == content.MAX_LEVEL and st["phase"] == "learn"
    await pl.play_round(1.0)
    assert pl.user["level"] == content.MAX_LEVEL + 1
    await pl.tap_label("Меню")
    assert "Все уровни пройдены" in pl.screen.text
    await pl.tap_label("Метод")
    assert pl.screen.text.count("<b>") == len(content.LESSONS) + 1 and "🔒" not in pl.screen.text
    await pl.tap_label("Меню"); await pl.tap_label("Прогресс")
    print("  " + pl.screen.text.replace("\n", " | "))
    met, firm = db.people_stats(pl.uid, game.FIRM_BOX)
    total = sum(l[0] for l in content.LEVELS) + content.LEVELS[-1][0]
    assert met == total, (met, total)
    # photos: every face is uploaded once, afterwards sent by its file id
    print(f"  uploads {pl.bot.uploads}, by id {pl.bot.by_id}")
    return pl


async def reviews(pl):
    """People come back: a day later all of them are due; right answers push them further away."""
    assert db.due_count(pl.uid, fake.time.time()) == 0
    await pl.tap_label("Меню")
    assert not any("Знакомые" in b[0] for b in pl.buttons())
    travel(21 * 3600)
    await pl.command("/start")
    due = db.due_count(pl.uid, fake.time.time())
    assert due == db.people_stats(pl.uid, 0)[0], due
    assert any(f"Знакомые · {due}" in b[0] for b in pl.buttons()), pl.buttons()
    rounds = 0
    while db.due_count(pl.uid, fake.time.time()):
        await pl.tap_label("Знакомые")
        rnd, st = pl.state()
        assert rnd["kind"] == "review" and len(st["people"]) <= game.REVIEW_MAX and st["phase"] == "quiz"
        assert "🕰" in pl.screen.text, pl.screen.text
        await pl.play_round(1.0, lambda pl, rnd, st: asyncio.sleep(0, check_sexes(pl, rnd, st)))
        assert "Знакомые" in pl.screen.text and "100%" in pl.screen.text
        rounds += 1
    boxes = [r[0] for r in db.conn().execute("SELECT box FROM people WHERE user_id=?", (pl.uid,))]
    assert set(boxes) == {2}, set(boxes)
    print(f"  reviews: {rounds} rounds, everyone in box 2")
    # the whole ladder: after the last gap a person is remembered for good
    for box in range(2, len(game.BOX_GAP)):
        travel(game.BOX_GAP[box] + 60)
        while db.due_count(pl.uid, fake.time.time()):
            await pl.command("/start")
            await pl.tap_label("Знакомые")
            await pl.play_round(1.0)
    left = db.conn().execute("SELECT COUNT(*) FROM people WHERE user_id=? AND retired=0", (pl.uid,)).fetchone()[0]
    assert left == 0, left
    assert db.next_due(pl.uid) is None
    print("  ladder: everyone remembered for good")


async def weak():
    """Wrong answers: correction screens, the person is asked again, the level is not passed."""
    pl = Player(1002)
    await pl.command("/start")
    await pl.tap_label("Начать")
    saw_fix = []
    async def on_step(pl, rnd, st):
        pl.check_clean()
        check_sexes(pl, rnd, st)
        if st["phase"] == "fix":
            saw_fix.append(pl.screen.text)
            assert "❌" in pl.screen.text
    await pl.play_round(0.0, on_step)
    assert saw_fix and pl.user["level"] == 1
    res = json.loads(db.get_round(pl.user["view_arg"], pl.uid)["result"])
    assert not res["passed"] and res["share"] == 0 and res["marks"] == "rrr", res
    assert "Ещё раз" in pl.buttons()[0][0] and "нужно 75%" in pl.screen.text, pl.screen.text
    n = db.conn().execute("SELECT COUNT(*) FROM answers WHERE user_id=? AND retry=1", (pl.uid,)).fetchone()[0]
    assert n == 3, n                               # everyone was asked once more
    assert db.due_count(pl.uid, fake.time.time()) == 0
    travel(601)
    await pl.tap_label("Меню")
    assert any("Знакомые · 3" in b[0] for b in pl.buttons()), pl.buttons()
    # a mixed player gets through the first levels sooner or later
    for _ in range(40):
        if pl.user["level"] > 6:
            break
        await pl.command("/start")
        await pl.tap_label("Играть")
        await pl.play_round(0.85, on_step)
    assert pl.user["level"] > 6, pl.user["level"]
    partial = db.conn().execute("SELECT COUNT(*) FROM answers WHERE user_id=? AND score>0 AND score<1",
                                (pl.uid,)).fetchone()[0]
    print(f"  weak player: level {pl.user['level']}, partly right answers {partial}, fix screens {len(saw_fix)}")
    print("  fix example: " + max(saw_fix, key=len).replace("\n", " | "))
    return pl


async def notes_and_hints():
    pl = Player(1003)
    db.touch_user(pl.uid, "t", "T"); db.set_user(pl.uid, level=4)
    await pl.command("/start")
    assert "Уровень 4" in pl.screen.text, pl.screen.text
    await pl.tap_label("Играть")
    assert "Связка" in pl.screen.text
    await pl.tap_label("Дальше")
    rnd, st = pl.state()
    p = db.get_person(st["people"][0], pl.uid)
    assert pl.screen.text == f"<b>{p['name']}</b>", pl.screen.text
    await pl.tap_label("💡")
    assert "💡" in pl.screen.text and "→" in pl.screen.text and not any(b[0] == "💡" for b in pl.buttons())
    await pl.say("у неё <b>волны</b> в кудрях & чайки")
    pl.check_clean()
    assert "💭 у неё &lt;b&gt;волны&lt;/b&gt; в кудрях &amp; чайки" in pl.screen.text, pl.screen.text
    for _ in range(4):
        await pl.tap_label("▶️" if "▶️" in pl.buttons()[-1][0] else "Проверка")
    rnd, st = pl.state()
    assert st["phase"] == "quiz" and "✍️ Имя?" in pl.screen.text
    # a wrong typed answer about the person with a note: the note is shown
    while True:
        rnd, st = pl.state()
        if not rnd: break
        q = st["q"]; person = db.get_person(q["pid"], pl.uid)
        if st["phase"] == "fix":
            if person["id"] == p["id"]:
                assert "💭" in pl.screen.text and "твой ответ: Абырвалг" in pl.screen.text, pl.screen.text
            await pl.tap_label("Дальше")
        elif person["id"] == p["id"] and not q["retry"]:
            await pl.say("Абырвалг")
        else:
            await pl.say(person["name"].lower().replace("ё", "е"))     # case and ё don't matter
    res = json.loads(db.get_round(pl.user["view_arg"], pl.uid)["result"])
    assert res["marks"].count("g") == 3 and res["marks"].count("r") == 1 and res["passed"], res
    # text outside a round is just removed
    await pl.say("привет")
    pl.check_clean()
    print("  notes, hints, typed answers: ok")


async def stale_and_leave():
    pl = Player(1004)
    await pl.command("/start")
    old_ui = pl.user["ui"]
    await pl.tap_label("Начать")
    await pl.tap_label("Дальше")            # lesson -> first person
    rnd, st = pl.state()
    assert st["phase"] == "learn" and st["i"] == 0
    ui = pl.user["ui"]
    await pl.tap(f"next:{ui}:")
    await pl.tap(f"next:{ui}:")             # a double tap: the second one changes nothing
    rnd, st = pl.state()
    assert st["i"] == 1, st["i"]
    await pl.tap(f"m:{old_ui}:play")        # a button from an old screen
    assert pl.state()[1]["i"] == 1
    pl.check_clean()
    # a stray old message with buttons is removed when pressed
    stray = pl.bot._new("text", "old", None)
    await pl.tap(f"m:{pl.user['ui']}:menu", msg_id=stray.message_id)
    pl.check_clean()
    assert pl.state()[1]["i"] == 1
    # /start in the middle shows the round again; /menu leaves it
    await pl.command("/start")
    pl.check_clean()
    assert pl.screen.kind == "photo" and pl.state()[1]["i"] == 1
    await pl.command("/menu")
    pl.check_clean()
    assert pl.state()[0] is None and pl.user["view"] == "menu"
    met = db.people_stats(pl.uid, 0)[0]
    total = db.conn().execute("SELECT COUNT(*) FROM people WHERE user_id=?", (pl.uid,)).fetchone()[0]
    assert met == total == 2, (met, total)          # the third person was never shown and is gone
    # a round left for a day is closed by itself
    await pl.tap_label("Играть")
    travel(13 * 3600)
    await pl.command("/start")
    assert pl.state()[0] is None and pl.user["view"] == "menu", pl.user["view"]
    pl.check_clean()
    assert "Знакомые" in " ".join(b[0] for b in pl.buttons())
    print("  stale buttons, /start, /menu, abandoned round: ok")


async def reminders():
    pl = Player(1005)
    db.conn().execute("UPDATE users SET remind=0")       # the other test players share the DB, not the chat
    await pl.command("/start")
    await pl.tap_label("Начать")
    await pl.play_round(1.0)
    ctx = pl.ctx
    await B.remind_job(ctx)
    assert len(pl.bot_messages()) == 1               # nothing is due yet, and the user was here just now
    travel(24 * 3600)
    await B.remind_job(ctx)
    msgs = pl.bot_messages()
    assert len(msgs) == 2 and "Помнишь" in msgs[-1].text, [m.text for m in msgs]
    assert msgs[-1].markup.inline_keyboard[0][0].text == "🔁 Знакомые · 3"
    await B.remind_job(ctx)
    assert len(pl.bot_messages()) == 2               # not twice a day
    travel(24 * 3600); await B.remind_job(ctx)
    assert len(pl.bot_messages()) == 2 and pl.user["remind_miss"] == 2     # the old reminder is replaced
    travel(24 * 3600); await B.remind_job(ctx)
    travel(24 * 3600); await B.remind_job(ctx)
    assert pl.user["remind_miss"] == 3 and len(pl.bot_messages()) == 2     # three unanswered: no more
    rem = pl.user["remind_msg"]
    await pl.tap("rm:go", msg_id=rem)
    pl.check_clean()
    rnd, st = pl.state()
    assert rnd["kind"] == "review" and pl.user["remind_miss"] == 0
    await pl.play_round(1.0)
    # switching reminders off from a reminder, on again in the progress screen
    travel(3 * 86400 + 3600); await B.remind_job(ctx)
    rem = pl.user["remind_msg"]; assert rem
    await pl.tap("rm:off", msg_id=rem)
    assert pl.user["remind"] == 0 and "не напоминаю" in pl.toasts[-1].lower()
    pl.check_clean()
    travel(2 * 86400); await B.remind_job(ctx)
    pl.check_clean()
    await pl.command("/start"); await pl.tap_label("Прогресс")
    assert "🔕 Не напоминаю" in pl.screen.text and pl.buttons()[1][0] == "✅ 🔕 Не надо"
    await pl.tap_label("🔔 Напоминать")
    assert pl.user["remind"] == 1 and pl.buttons()[0][0] == "✅ 🔔 Напоминать" and "🔔 Напоминаю" in pl.screen.text
    print("  reminders: ok")


async def face_pool():
    """More people than faces: old people give way, nothing breaks."""
    pl = Player(1006)
    db.touch_user(pl.uid, "t", "T"); db.set_user(pl.uid, level=13)
    await pl.command("/start")
    rounds = len(game.FACES) // 12 + 3
    for _ in range(rounds):
        await pl.tap_label("▶️")
        rnd, st = pl.state()
        people = db.get_people(st["people"], pl.uid)
        assert len({p["face"] for p in people.values()}) == 12 and len({p["name"] for p in people.values()}) == 12
        assert len({p["sex"] for p in people.values()}) == 1
        for p in people.values():
            assert game.FACES[p["face"]] == p["sex"]
            pool = content.MALE if p["sex"] == "m" else content.FEMALE
            assert p["name"] in pool and p["surname"].endswith(("а", "я") if p["sex"] == "f" else ("в", "н", "й"))
        await pl.play_round(1.0)
    n = db.conn().execute("SELECT COUNT(*), COUNT(DISTINCT face) FROM people WHERE user_id=?", (pl.uid,)).fetchone()
    assert n[0] == n[1] <= len(game.FACES), tuple(n)
    print(f"  face pool: {rounds} rounds of 12 with {len(game.FACES)} faces, people kept {n[0]}")


async def mixed_round():
    """A round started before rounds became single-sex (2 women, 3 men): «Где …?» still shows one sex only,
    people met earlier fill the picture."""
    pl = Player(1007)
    db.touch_user(pl.uid, "t", "T")
    with db.tx():
        old_women = game.new_people(pl.uid, 3, ("name",), "f")
        for pid in old_women:
            game._meet(pl.uid, pid)
        women = game.new_people(pl.uid, 2, ("name", "job"), "f")
        men = game.new_people(pl.uid, 3, ("name", "job"), "m")
    st = {"people": women + men}
    for target in women + men:
        for _ in range(10):
            q = game._prepare(pl.uid, "level", st, {"t": "face", "pid": target, "retry": False})
            shown = db.get_people(q["faces"], pl.uid)
            sex = db.get_person(target, pl.uid)["sex"]
            want = 4 if sex == "f" else 3            # 2 women + 3 met before; 3 men and nobody else
            assert len(q["faces"]) == want and {x["sex"] for x in shown.values()} == {sex}, \
                [(x["name"], x["sex"]) for x in shown.values()]
    # nobody to fill with: fewer faces, still one sex, and the buttons match
    pl2 = Player(1008)
    db.touch_user(pl2.uid, "t", "T")
    with db.tx():
        women = game.new_people(pl2.uid, 2, ("name",), "f")
        men = game.new_people(pl2.uid, 3, ("name",), "m")
    q = game._prepare(pl2.uid, "level", {"people": women + men}, {"t": "face", "pid": women[0], "retry": False})
    assert sorted(q["faces"]) == sorted(women), q["faces"]
    # such a question on screen: two faces, two buttons
    with db.tx():
        rid = db.new_round(pl2.uid, "level", 3, {"phase": "quiz", "mode": "choice", "reverse": 1, "people": women + men,
                                                 "i": 0, "hint": False, "queue": [], "q": q, "marks": "", "sum": 0.0,
                                                 "total": 6})
        db.set_view(pl2.uid, "round", rid)
    await pl2.command("/start")
    assert pl2.screen.kind == "photo" and [b[0] for b in pl2.buttons()] == ["1", "2"], pl2.buttons()
    right = q["faces"].index(women[0])
    await pl2.tap(f"a:{pl2.user['ui']}:{right}")
    rnd = db.get_round(rid, pl2.uid)
    assert json.loads(rnd["state"])["marks"] == "g"
    print("  mixed old round: same-sex faces only")


async def main():
    print("perfect player:"); pl = await perfect()
    print("reviews:"); await reviews(pl)
    print("weak player:"); await weak()
    print("other:")
    await notes_and_hints(); await stale_and_leave(); await reminders(); await face_pool(); await mixed_round()
    print("ALL OK")

asyncio.run(main())
