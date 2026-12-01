"""Telegram fails in the middle of any step: no answer is lost or counted twice, the screen comes back."""
import asyncio, json, random
import fake
from fake import B, Player, content, db, game
from telegram.error import TimedOut

_sleep = asyncio.sleep
asyncio.sleep = lambda s: _sleep(0)                # no real pauses between the attempts
uid = [5000]


async def step(pl, k):
    """The k-th action of a scripted game: level 1, then level 4 with typed answers (a perfect player)."""
    rnd, st = pl.state()
    ui = pl.user["ui"] if pl.user else 0
    if k == 0:
        return await pl.command("/start")
    if not rnd:
        return await pl.tap(f"m:{ui}:play")
    if st["phase"] == "lesson": return await pl.tap(f"go:{ui}:")
    if st["phase"] == "learn": return await pl.tap(f"next:{ui}:")
    if st["phase"] == "fix": return await pl.tap(f"ok:{ui}:")
    q = st["q"]; p = db.get_person(q["pid"], pl.uid)
    opts = q["opts"].get("name")
    if opts: return await pl.tap(f"a:{ui}:{opts.index(p['name'])}")
    return await pl.say(p["name"])


def snapshot(pl):
    rnd, st = pl.state()
    u = pl.user
    core = (u["view"], u["level"], rnd and rnd["level"], st and (st["phase"], st["i"], st["marks"], len(st["queue"])))
    answers = db.conn().execute("SELECT COUNT(*) FROM answers WHERE user_id=?", (pl.uid,)).fetchone()[0]
    return core, answers


async def new_player(level):
    uid[0] += 1
    pl = Player(uid[0])
    if level > 1:
        db.touch_user(pl.uid, "t", "T")
        db.set_user(pl.uid, level=level, lessons=json.dumps(list(range(1, level + 1))))
    return pl


async def scenario(level, steps):
    # the reference run without failures
    random.seed(1); ref = await new_player(level); want = []
    for k in range(steps):
        await step(ref, k); want.append(snapshot(ref))
    assert want[-1][0][0] == "result", want[-1]
    cases = 0
    for fail_step in range(steps):
        for nth in (1, 2, 3, 4):
            for lost in (False, True):
                random.seed(1); pl = await new_player(level)
                for k in range(steps):
                    if k == fail_step:
                        pl.bot.fail_at, pl.bot.lost = pl.bot.calls + nth, lost
                    await step(pl, k)                    # must not raise
                    pl.bot.fail_at = None
                    got = snapshot(pl)
                    assert got == want[k], (level, fail_step, nth, lost, k, got, want[k])
                    scr = pl.screen
                    assert scr is not None, (fail_step, nth, lost, k)
                    assert all(d.split(":")[1] == str(pl.user["ui"]) for _, d in pl.buttons()), pl.buttons()
                    extra = [m for m in pl.bot.msgs.values() if m.message_id != scr.message_id]
                    assert len(extra) <= 1, (fail_step, nth, lost, k, [(m.kind, m.text) for m in extra])
                    # what is left over (a send whose answer got lost, the user's undeleted message) is a dead
                    # bot message at most: its buttons remove it and change nothing
                    for m in extra:
                        if m.kind != "user" and m.markup:
                            await pl.tap(m.markup.inline_keyboard[0][0].callback_data, msg_id=m.message_id)
                            assert m.message_id not in pl.bot.msgs and snapshot(pl) == want[k]
                        pl.bot.msgs.pop(m.message_id, None)
                cases += 1
    return cases


async def outage():
    """Telegram is down for a while: both attempts to show the screen fail. The next tap brings it back."""
    pl = await new_player(1)
    await pl.command("/start")
    await pl.tap_label("Начать"); await pl.tap_label("Дальше")
    ui = pl.user["ui"]
    old_buttons = pl.buttons()
    real = pl.bot._tick
    def down(name, done=None): raise TimedOut("down")
    pl.bot._tick = down
    await pl.tap(f"next:{ui}:")                       # accepted and saved, but the screen could not be shown
    assert pl.state()[1]["i"] == 1
    pl.bot._tick = real
    (old,) = pl.bot_messages()                        # the user still sees the old screen
    assert [(b.text, b.callback_data) for b in old.markup.inline_keyboard[0]] == old_buttons
    await pl.tap(old_buttons[-1][1], msg_id=old.message_id)   # taps again: nothing is counted, the screen is back
    assert pl.state()[1]["i"] == 1, pl.state()[1]["i"]
    pl.check_clean()
    assert pl.buttons() != old_buttons and pl.buttons()[-1][1] == f"next:{pl.user['ui']}:"
    p = db.get_person(pl.state()[1]["people"][1], pl.uid)
    assert p["name"] in pl.screen.text
    # the same during /start
    pl.bot._tick = down
    await pl.command("/start")
    pl.bot._tick = real
    await pl.command("/start")
    assert pl.screen and p["name"] in pl.screen.text
    pl.check_clean()          # what could not be deleted during the outage is deleted now
    assert pl.user["trash"] == "[]"
    print("  outage: ok")


async def main():
    n = await scenario(1, 9)      # /start, play, lesson, 3 people, 3 answers
    print(f"  level 1 with buttons: {n} failure cases ok")
    n = await scenario(4, 10)     # /start, play, 4 people, 4 typed answers
    print(f"  level 4 with typed answers: {n} failure cases ok")
    await outage()
    print("NETWORK OK")

asyncio.run(main())
