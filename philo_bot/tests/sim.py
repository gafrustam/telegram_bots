"""The real agent processes against the real model, with a fake Telegram, in real time.

Lines of the script come from stdin: a message from the user, "/debate тема", "/wait 90" (seconds of user
silence), "/people Кант Ницше" (who is in the chat). python tests/sim.py [--speed N] < script
"""
import asyncio, os, sys, tempfile, time, types
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
if "--speed" in sys.argv:
    os.environ["AGENT_SPEED"] = sys.argv[sys.argv.index("--speed") + 1]
os.environ["AGENT_HOURS"] = "0-24"
import bot
bot.STATE_FILE = Path(tempfile.mkdtemp()) / "state.json"; bot.state.clear()
t0 = time.time()
def stamp(): return f"{time.time() - t0:6.1f}s"
spent = {}

def journal(text):
    if text.startswith(("💭", "❌")): print(f"{stamp()}    {text}", flush=True)
bot.journal = journal
real_on_agent = bot.on_agent
async def on_agent(room, pid, event):
    if "tokens" in event: spent[pid] = event["tokens"]
    await real_on_agent(room, pid, event)
bot.on_agent = on_agent

class FakeBot:
    n = 100; typing = 0
    async def send_message(self, chat_id, text, **kw):
        self.n += 1
        print(f"\n{stamp()}{' 🔕' if kw.get('disable_notification') else ' 🔔'} {text}\n", flush=True)
        return types.SimpleNamespace(message_id=self.n)
    async def send_chat_action(self, *a): self.typing += 1
    async def delete_message(self, *a): pass

def upd(text):
    user = types.SimpleNamespace(id=1, first_name="Рустам")
    chat = types.SimpleNamespace(id=1, type="private")
    return types.SimpleNamespace(effective_user=user, effective_chat=chat, message=types.SimpleNamespace(text=text, message_id=1))

async def main():
    b = FakeBot(); ctx = types.SimpleNamespace(bot=b, args=[])
    bot.is_allowed = lambda u: True
    bot.RATE_LIMIT = (10**6, 10.0)
    room = bot.room_of(b, 1)
    st = bot.chat_state(1)
    st["participants"], st["welcome"] = ["sartre", "nietzsche", "kant"], False    # «/people …» changes them
    for text in sys.stdin.read().splitlines():
        if not text.strip(): continue
        if text.startswith("/wait"):
            await asyncio.sleep(float(text.split()[1])); continue
        print(f"\n{stamp()} >>> {text}", flush=True)
        if text.startswith("/people"):
            for name in text.split()[1:]:
                await bot.add_people(b, 1, [name])
        elif text.startswith("/debate"):
            ctx.args = text.split()[1:]
            await bot.handle_debate(upd(text), ctx)
        else:
            await bot.handle_message(upd(text), ctx)
    log = bot.state["1"]["log"]
    said = [e["name"] for e in log if e["k"] == "p"]
    print(f"\nreplies: {len(said)}", {n: said.count(n) for n in set(said)}, "tokens:", spent, "total", sum(spent.values()))
    await bot.on_shutdown(None)
    await bot.gonka.http.aclose()
asyncio.run(main())
