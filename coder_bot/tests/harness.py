"""A fake Telegram around the real bot code, for tests/flows.py and tests/live.py."""
import asyncio, json, os, sys, tempfile, time
from pathlib import Path
from types import SimpleNamespace as NS
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
TMP = Path(tempfile.mkdtemp())
USER = 111111111
os.environ.update(TELEGRAM_BOT_TOKEN="1:x", ALLOWED_USER_ID=str(USER), FAKE_LOG=str(TMP / "calls.jsonl"), CLAUDE_WORKDIR=str(TMP),
                  AGY_BIN=str(ROOT / "tests/fake_agy.py"))
os.environ.setdefault("CLAUDE_BIN", str(ROOT / "tests/fake_claude.py"))
os.environ.setdefault("CODEX_BIN", str(ROOT / "tests/fake_codex.py"))
import bot
bot.STATE_FILE = TMP / "state.json"; bot.state.clear()     # never the real chat
bot.OUTBOX_DIR = TMP / "outbox"; bot.UPLOADS_DIR = TMP / "uploads"
bot.IDLE_GRACE = 0.6; bot.STOP_GRACE = 0.5
written = []
bot.journal.write = lambda lines: written.append("\n".join(lines))
bot.journal.changed_files = lambda roots, since: []
# never the real services: a test with two agents would stop the owner's bots
units = {"active": set(bot.SPARE_UNITS), "calls": []}
async def fake_systemctl(*args):
    units["calls"].append(args)
    (units["active"].difference_update if args[0] == "stop" else units["active"].update)(args[1:])
    return True
async def fake_unit_active(unit): return unit in units["active"]
bot.systemctl, bot.unit_active = fake_systemctl, fake_unit_active


class Msg:
    n = 1000
    def __init__(self, b, text=None, reply_to=None, caption=None):
        Msg.n += 1
        self.b, self.text, self.caption, self.message_id = b, text, caption, Msg.n
        self.chat = NS(id=USER, type="private", send_message=lambda t: b.send_message(USER, t)); self.chat_id = USER; self.reactions = []
        self.photo = None; self.document = None; self.media_group_id = None
    def get_bot(self): return self.b
    async def reply_text(self, text, reply_markup=None, **kw):
        if self.b.fail_replies:
            self.b.fail_replies -= 1
            raise bot.TimedOut("lost")
        return self.b.record(text, reply_markup, kw)
    async def delete(self): self.b.deleted.append(self.message_id)
    async def set_reaction(self, emoji): self.reactions.append(emoji)
    async def reply_document(self, f, filename=None, caption=None, **kw):
        m = self.b.record(f"📎 {filename}" + (f"\n{caption}" if caption else ""), None, kw); m.document_caption = caption; return m


class Bot:
    def __init__(self): self.log = []; self.deleted = []; self.edits = []; self.fail_replies = 0; self.fail_sends = 0; self.commands = []
    def record(self, text, markup, kw):
        m = Msg(self, text); m.markup = markup; m.silent = kw.get("disable_notification"); m.parse_mode = kw.get("parse_mode")
        self.log.append(m); return m
    async def send_message(self, chat_id, text, reply_markup=None, disable_notification=None, **kw):
        if self.fail_sends:
            self.fail_sends -= 1
            raise bot.NetworkError("lost")
        return self.record(text, reply_markup, {**kw, "disable_notification": disable_notification})
    async def delete_message(self, chat_id, msg_id): self.deleted.append(msg_id)
    async def edit_message_text(self, text, chat_id=None, message_id=None, reply_markup=None):
        self.edits.append((message_id, text)); m = next((x for x in self.log if x.message_id == message_id), None)
        if m: m.text, m.markup = text, reply_markup
    async def send_chat_action(self, *a): pass
    async def delete_my_commands(self): pass
    async def set_my_commands(self, commands, scope=None): self.commands = commands
    def texts(self): return [m.text for m in self.log if m.message_id not in self.deleted]
    def replies(self):
        return [t for t in self.texts() if t.startswith(("✅", "❌", "⏹ Остановлено", "⛔️", "🤝")) or
                (t.startswith("💬") and "⏱" in t.split("\n", 1)[0])]
    def btw(self): return [t for t in self.texts() if t.startswith("💬") and "⏱" in t.split("\n", 1)[0]]
    def panel(self):
        return next((m for m in reversed(self.log) if m.message_id not in self.deleted and m.markup and "run:" in str(m.markup.to_dict()) or
                     (m.message_id not in self.deleted and m.text == "⏹ Останавливаю…")), None)
    def buttons(self, m): return [b.text for row in m.markup.inline_keyboard for b in row] if m.markup else []


b = Bot()
ctx = NS(bot=b, application=NS(bot=b, job_queue=NS(run_once=lambda *a, **k: None)), args=[])
user = NS(id=USER, username="x", first_name="x", last_name=None)
chat = NS(id=USER, type="private")
def upd(m): return NS(effective_user=user, effective_chat=chat, message=m, callback_query=None)
async def press(data, panel=None):
    panel = panel or b.panel()
    answered = []
    async def answer(text=None): answered.append(text)
    q = NS(data=data, message=panel, answer=answer)
    await bot.handle_run_button(NS(effective_user=user, effective_chat=chat, callback_query=q, message=None), ctx)
    return answered
def text(t): return upd(Msg(b, t))
async def send(t):
    m = Msg(b, t)
    await bot.handle_message(upd(m), ctx)
    return m
def start(t):
    m = Msg(b, t)
    return m, asyncio.create_task(bot.handle_message(upd(m), ctx))
async def until(check, seconds=8.0, what=""):
    end = time.time() + seconds
    while time.time() < end:
        if check():
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"timed out: {what}\n{b.texts()}")
def calls(): return [json.loads(x) for x in (TMP / "calls.jsonl").read_text().splitlines()]
def fresh(): b.log.clear(); b.deleted.clear(); b.edits.clear(); written.clear(); bot.state.clear()
async def idle():
    await until(lambda: not bot.active_runs and not bot.running_tasks, what="idle")
    await asyncio.sleep(0.05)


def current_run():
    return bot.active_runs[USER, bot.session_key(bot.model_key(bot.chat_state(USER)))]
