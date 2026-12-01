"""The same flows with the real Claude Code on a cheap model, Telegram is still fake: python tests/live.py"""
import os, sys
from pathlib import Path
os.environ["CLAUDE_BIN"] = "claude"
sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import *
from harness import asyncio, bot, time, b, ctx, USER, written, json, TMP

bot.MODELS["opus_high"] = ("Opus high", "haiku", "low")
bot.BTW_EFFORT = "low"
bot.STOP_GRACE = 5; bot.IDLE_GRACE = 30
WAIT = 'python3 -c "import time; time.sleep({})"'


def task(seconds, then):
    return f"Запусти инструментом Bash на переднем плане, не в фоне, ровно эту команду: {WAIT.format(seconds)}  После этого {then}"


async def main():
    # a follow-up reaches the running task
    t0 = time.time()
    m, t = start(task(10, "ответь: готово"))
    await until(lambda: bot.active_runs and current_run().session, 30, "started")
    await asyncio.sleep(3)
    f = await send("В конце ответа обязательно напиши слово БАНАН.")
    await t
    print(f"[{time.time()-t0:5.1f}s] follow-up:", b.replies(), f.reactions, flush=True)
    assert "БАНАН" in b.replies()[-1] and f.reactions == ["👀", "👌"], (b.texts(), f.reactions)
    assert len(b.replies()) == 1

    # /btw while a command runs: answered at once, knows the conversation, the task goes on
    fresh()
    t0 = time.time()
    m, t = start("Запомни кодовое слово ЖИРАФ. " + task(25, "ответь: готово"))
    await until(lambda: bot.active_runs and current_run().session, 30, "started")
    await asyncio.sleep(5)
    await press("run:btw")
    q = await send("Какое кодовое слово я просил запомнить?")
    said = [x for x in b.texts() if x.startswith("💬 ⏱")]
    print(f"[{time.time()-t0:5.1f}s] btw:", said, "task still running:", bool(bot.active_runs), flush=True)
    assert said and "ЖИРАФ" in said[0] and bot.active_runs, b.texts()
    await t
    print(f"[{time.time()-t0:5.1f}s] main:", b.replies()[-1:], flush=True)
    assert "⏹" not in b.replies()[-1] and b.replies()[-1].startswith("✅"), b.texts()

    # stop in the middle of a command, the session survives, the command is dead
    fresh()
    t0 = time.time()
    mark = TMP / "done.txt"
    m, t = start("Запомни кодовое слово СЛОН. Запусти инструментом Bash на переднем плане, не в фоне, ровно эту команду: "
                 f"python3 -c \"import time; time.sleep(60); open('{mark}','w').write('x')\"  После этого ответь: готово")
    await until(lambda: bot.active_runs and current_run().session, 30, "started")
    await asyncio.sleep(6)
    began = time.time()
    await press("run:stop")
    await t
    print(f"[{time.time()-t0:5.1f}s] stop took {time.time()-began:.1f}s:", b.texts()[:2], flush=True)
    assert time.time() - began < 4 and any(x.startswith("⏹ Остановлено") for x in b.texts()), b.texts()
    assert not any(x.startswith(("❌", "✅")) for x in b.texts()), b.texts()
    await send("Какое кодовое слово я просил запомнить? Ответь одним словом.")
    print(f"[{time.time()-t0:5.1f}s] after stop:", b.replies()[-1:], flush=True)
    assert "СЛОН" in b.replies()[-1].upper(), b.texts()
    assert not mark.exists()

    # stop with a follow-up in the queue: it doesn't start
    fresh()
    t0 = time.time()
    mark = TMP / "queued.txt"
    m, t = start(task(40, "ответь: готово"))
    await until(lambda: bot.active_runs and current_run().session, 30, "started")
    await asyncio.sleep(4)
    await send(f"И ещё: создай файл {mark} со словом привет.")
    await asyncio.sleep(1)
    await press("run:stop")
    await t
    await asyncio.sleep(4)
    print(f"[{time.time()-t0:5.1f}s] stop with a queue:", b.texts()[:2], "file:", mark.exists(), flush=True)
    assert not mark.exists() and len(b.replies()) == 1 and b.replies()[0].startswith("⏹ Остановлено"), b.texts()

    # a task that leaves something in the background: the first answer comes at once, a message gets through
    fresh()
    t0 = time.time()
    m, t = start("Запусти инструментом Bash с параметром run_in_background=true команду: python3 -c \"import time; time.sleep(15)\". Сразу после запуска ответь одним словом: запустил")
    await until(lambda: b.replies(), 40, "the first answer")
    print(f"[{time.time()-t0:5.1f}s] first answer:", b.replies(), "running:", bool(bot.active_runs), flush=True)
    assert bot.active_runs
    f = await send("Сколько будет 2+2? Ответь одним числом.")
    await t
    print(f"[{time.time()-t0:5.1f}s] all:", [x.split(chr(10)*2)[-1][:70] for x in b.replies()], f.reactions, flush=True)
    assert any("4" in x for x in b.replies()), b.texts()
    await asyncio.sleep(0.3)
    print("OK")

asyncio.run(asyncio.wait_for(main(), 240))
