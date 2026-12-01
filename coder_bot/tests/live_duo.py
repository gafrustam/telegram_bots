"""«🤝 Вместе» with the real Claude Code and Codex on cheap models, Telegram is still fake: python tests/live_duo.py"""
import os, sys
from pathlib import Path
os.environ["CLAUDE_BIN"] = "claude"
os.environ["CODEX_BIN"] = "codex"
sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import *
from harness import asyncio, bot, time, b, ctx, USER, written, TMP

bot.MODELS[bot.DUO_LEAD] = ("Opus max", "haiku", "low")
bot.CODEX_MODELS[bot.DUO_HELPER] = ("Astra ultra", "gpt-6-luna", "low")
bot.STOP_GRACE = 5; bot.IDLE_GRACE = 30


async def main():
    target = TMP / "calc.py"
    target.write_text("def add(a, b):\n    return a - b\n")
    bot.state.setdefault(str(USER), {})["model"] = bot.DUO
    bot.chat_state(USER)
    t0 = time.time()
    await send(f"В файле {target} функция add должна складывать числа. Почини её, ничего больше не меняй.")
    print(f"[{time.time() - t0:5.1f}s]")
    for m in b.log:
        if m.message_id not in b.deleted:
            print("---", m.text[:700])
    final = b.replies()[-1]
    assert final.startswith("🤝 Мы закончили"), b.texts()
    assert "a + b" in target.read_text(), target.read_text()
    pair = bot.state[str(USER)]["duo_session"]
    assert pair.get("claude") and pair.get("codex"), pair
    print("OK", pair)

asyncio.run(asyncio.wait_for(main(), 900))
