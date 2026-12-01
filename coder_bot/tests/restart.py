"""Interrupt a fake Claude turn and recover its on-disk checkpoint through startup."""
import asyncio
import json
import os
import signal
from types import SimpleNamespace

from harness import current_run, TMP, USER, b, bot, calls, ctx, send, start, until


async def main():
    _, task = start("SLOW 0.5 первая задача")
    await until(lambda: bot.chat_state(USER).get("active_by_engine", {}).get("session", {}).get("session"))
    await send("проверь также сборку")
    before = json.loads(bot.STATE_FILE.read_text())[str(USER)]["active_by_engine"]["session"]
    assert "проверь также сборку" in before["prompt"]
    outbox = bot.OUTBOX_DIR / before["outbox"]
    outbox.mkdir(parents=True)
    proc = current_run().proc
    bot.shutting_down = True
    os.killpg(proc.pid, signal.SIGTERM)
    await task
    bot.shutting_down = False

    saved = json.loads(bot.STATE_FILE.read_text())
    assert saved[str(USER)]["resume"][0]["session"] == before["session"]
    # A hard kill instead leaves the same checkpoint in 'active'.
    saved[str(USER)]["active"] = saved[str(USER)]["resume"].pop()
    bot.state = saved

    tasks = []
    app = SimpleNamespace(bot=b, job_queue=ctx.application.job_queue,
                          create_task=lambda coro: tasks.append(asyncio.create_task(coro)))

    async def blocked_usage():
        return {"five_hour": (100, 1900000000)}

    bot.fetch_usage = blocked_usage
    await bot.on_startup(app)
    assert outbox.exists()
    await bot._limit_watch(app)
    await bot._limit_watch(app)
    assert len(tasks) == 1
    await tasks[0]
    args = calls()[-1]
    assert args[args.index("--resume") + 1] == before["session"]
    after = json.loads(bot.STATE_FILE.read_text())[str(USER)]
    assert not after.get("resume") and not after.get("active_by_engine")
    assert any("проверь также сборку" in text for text in b.replies())
    print("OK")


if __name__ == "__main__":
    asyncio.run(main())
