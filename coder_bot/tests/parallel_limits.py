"""Exercise independent pending queues and a Codex CLI quota rejection."""
import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

from harness import USER, TMP, bot, b, ctx, calls, start, until, press, send


async def main():
    codex = TMP / "fake_codex"
    codex.write_text('''#!/usr/bin/python3
import sys,json,time
from pathlib import Path
def emit(**row):
    print(json.dumps(row), flush=True)
if sys.argv[1] == "app-server":
    for line in sys.stdin:
        req=json.loads(line)
        result={"rateLimits":{"primary":{"usedPercent":100,"resetsAt":int(time.time())+180,"windowDurationMins":300}}}
        emit(id=req["id"], result=result)
    sys.exit()
prompt=sys.stdin.read()
emit(type="thread.started", thread_id="test-codex")
if "resume" not in sys.argv:
    emit(type="turn.failed",error={"message":"You've hit your usage limit."})
    sys.exit(1)
assert "test-codex" in sys.argv
while not Path("release").exists():
    time.sleep(0.03)
emit(type="item.completed",item={"type":"agent_message","text":"Codex finished"})
emit(type="turn.completed")
''')
    codex.chmod(0o755)
    bot.CODEX_BIN = str(codex)
    st = bot.chat_state(USER)
    st["model"] = "codex_work"
    await send("сделай задачу")
    assert "Codex" in b.replies()[-1] and "5-часовой" in b.replies()[-1]
    pending, = st["resume"]
    assert pending["session"] == "test-codex" and 235 < pending["not_before"] - time.time() <= 240
    assert not st.get("limit_until")
    assert st["codex_limit_until"] and st["codex_limit_kind"] == "five_hour", "Codex's limit is noted apart"
    # A Claude block must not block a due Codex retry.
    pending["not_before"] = 0
    st["codex_limit_until"] = None
    tasks = []
    app = SimpleNamespace(bot=b, job_queue=ctx.application.job_queue,
                          create_task=lambda coro: tasks.append(asyncio.create_task(coro)))

    async def blocked():
        return {"five_hour": (100, time.time() + 300)}

    bot.fetch_usage = blocked
    await bot._limit_watch(app)
    await until(lambda: st.get("active_by_engine", {}).get("codex_session", {}).get("session"))
    assert len(tasks) == 1

    # Claude's limit now clears while the resumed Codex process is still working.
    async def available():
        return {"five_hour": (50, time.time() + 300)}

    bot.fetch_usage = available
    st["resume"].append(dict(pending, id="claude-test", msg=29, session="claude-original",
                             model="opus_max", prompt="SLOW 1 Claude", log_text="Claude"))
    await bot._limit_watch(app)
    await bot._limit_watch(app)
    await until(lambda: bot.active_runs.get((USER, "session")) and bot.active_runs[USER, "session"].session)
    assert len(tasks) == 2
    assert set(json.loads(bot.STATE_FILE.read_text())[str(USER)]["active_by_engine"]) == {"codex_session", "session"}
    assert calls()[-1][calls()[-1].index("--resume") + 1] == "claude-original"
    # The Claude panel routes a follow-up even though Codex is selected.
    claude = bot.active_runs[USER, "session"]
    await press("run:more", next(m for m in b.log if m.message_id == claude.panel))
    await send("проверь файл")
    assert claude.follow_ups == ["проверь файл"]
    await tasks[1]
    assert set(st["active_by_engine"]) == {"codex_session"}
    (TMP / "release").touch()
    await tasks[0]
    assert "Codex finished" in b.replies()[-1] and st["codex_session"] == "test-codex"
    assert not st["resume"] and not st["active_by_engine"] and st["model"] == "codex_work"
    print("OK")


if __name__ == "__main__":
    asyncio.run(main())
