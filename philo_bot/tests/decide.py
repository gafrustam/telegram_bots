"""How agents decide on the real model, without the waiting: python tests/decide.py [times] [scene] [sartre,kant,…]

Each scene is a state of the chat; every persona looks at it `times` times. Prints how often each of them
writes, waits or keeps quiet, with a sample of what it thought. Costs about 6 thousand tokens per look.
"""
import asyncio, os, sys, time
from collections import Counter
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ["AGENT_HOURS"] = "0-24"
import bot            # loads .env
import agent as A
from personas import BUILTIN

now = time.time()
def u(t, ago=20): return {"k": "u", "id": None, "name": "Рустам", "t": t, "ts": now - ago}
def p(pid, t, ago=10, **kw): return {"k": "p", "id": pid, "name": BUILTIN[pid]["short"], "t": t, "ts": now - ago, **kw}

JOB = "Как думаете, стоит ли в сорок лет бросать стабильную работу ради своего дела, если есть двое детей и ипотека?"
TALK = [u(JOB, 200),
        p("sartre", "Сорок лет не приговор, а выбор. Ответственность за детей никуда не денется, решаешь ты.", 180),
        p("kant", "Сформулируйте правило: можно рисковать всем ради своего дела. Если так начнут все, семьи посыплются.", 150),
        p("nietzsche", "Стабильность — красивое слово для медленной смерти. Ты ищешь разрешения или хочешь, чтобы тебя отговорили?", 120)]
SCENES = {
    "вопрос всем, ещё никто не ответил": ([u(JOB, 3)], A.NEW, 0),
    "вопрос лично Ницше": ([*TALK, u("Ницше, а ты сам бы бросил?", 3)], A.NEW, 4),
    "ок спасибо": ([*TALK, u("ок спасибо", 3)], A.NEW, 4),
    "Сартр ответил Канту, спор идёт": ([*TALK, p("sartre", "Кант, ты снова про всех, а он про себя, с его детьми и его ипотекой. Никакой закон не выберет за него.", 4)], A.NEW, 4),
    "Ницше ответил на вопрос человека": ([*TALK, u("Ницше, а ты сам бы бросил?", 40), p("nietzsche", "Бросил бы. Я бросал всё, когда оставаться значило умереть внутри.", 4)], A.NEW, 5),
    "пауза 6 минут после спора": ([*[{**e, "ts": e["ts"] - 360} for e in TALK]], A.LULL, 4),
    # the user is away: nobody should talk about his silence, ask him again or sum the talk up
    "тишина: Рустаму задали вопрос, он не ответил, пауза": (
        [*[{**e, "ts": e["ts"] - 900} for e in TALK], p("sartre", "Рустам, а ты сам бы бросил?", 880)], A.LULL, 5),
    "тишина: спор идёт, Рустам не пишет 20 минут": (
        [*[{**e, "ts": e["ts"] - 1200} for e in TALK],
         p("sartre", "Кант, ты опять про всех. А он спрашивал про себя, с его детьми и ипотекой.", 60),
         p("kant", "Сартр, без правила любой выбор превращается в каприз, даже с ипотекой.", 20)], A.NEW, 4),
    "тишина: после «спасибо» прошло 3 часа": (
        [*[{**e, "ts": e["ts"] - 10800} for e in TALK], u("спасибо", 10790)], A.LULL, 5),
}

async def look(scene, pid, gate):
    entries, why, since = SCENES[scene]
    me = A.Agent(dict(id=pid, persona=BUILTIN[pid], people=list(dict.fromkeys(["Сартр", "Ницше", "Кант", BUILTIN[pid]["short"]])), user="Рустам", auto=True,
                      joined=False, log=[dict(e) for e in entries]))
    async with gate:
        try:
            d = await me.think(why, None, since)
            return pid, d, (me.pointless(d.text) if d.kind == A.WRITE else "")
        except bot.gonka.GonkaError as e:
            return pid, A.Decision("ОШИБКА", thought=str(e)[:100]), ""

async def main():
    times = int(sys.argv[1]) if len(sys.argv) > 1 else 3
    only = sys.argv[2] if len(sys.argv) > 2 else ""
    people = sys.argv[3].split(",") if len(sys.argv) > 3 else ["sartre", "nietzsche", "kant"]
    gate = asyncio.Semaphore(4)
    for scene in SCENES:
        if only not in scene: continue
        results = await asyncio.gather(*(look(scene, pid, gate) for pid in people for _ in range(times)))
        print(f"\n## {scene}")
        for pid in people:
            mine = [(d, why_not) for who, d, why_not in results if who == pid]
            print(f"  {BUILTIN[pid]['short']:7}", dict(Counter(d.kind for d, _ in mine)))
            for d, why_not in mine[:2]:
                print(f"      {d.kind} {d.wait or ''}: {d.thought[:110]}" + (f" | {d.text[:160]}" if d.text else "")
                      + (f"  [не уйдёт в чат: {why_not}]" if why_not else ""))
    await bot.gonka.http.aclose()
asyncio.run(main())
