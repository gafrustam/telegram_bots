"""Fake Telegram bot and helpers for the scenario tests (no network, temporary DB)."""
import asyncio, os, sys, random, json, time
from types import SimpleNamespace
sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent.parent))   # the bot dir
os.environ["TELEGRAM_BOT_TOKEN"] = "000:fake"
import db
db.DB_PATH = __import__("pathlib").Path("/tmp/iq_bot_test.db")
if db.DB_PATH.exists(): db.DB_PATH.unlink()
import activity_log
activity_log.LOG_DIR = __import__("pathlib").Path("/tmp/iq_bot_test_logs")
import bot as B
from items import digits
B.SPAN_LEAD = 0.05
B.RATE_LIMIT = (10**6, 10.0)
digits.SHOW_SECONDS = 0.02

class Msg:
    def __init__(self, mid, kind, text=None, caption=None, markup=None):
        self.message_id, self.kind, self.text, self.caption, self.markup = mid, kind, text, caption, markup

class FakeBot:
    def __init__(self):
        self.mid = 100; self.msgs = {}; self.log = []; self.photos = 0
    def _new(self, kind, **kw):
        self.mid += 1; m = Msg(self.mid, kind, **kw); self.msgs[self.mid] = m; return m
    async def send_message(self, chat_id, text, parse_mode=None, reply_markup=None):
        self.log.append(("send_text", text[:60])); return self._new("text", text=text, markup=reply_markup)
    async def send_photo(self, chat_id, photo, caption=None, parse_mode=None, reply_markup=None):
        assert isinstance(photo, bytes) and len(photo) > 1000
        self.photos += 1
        self.log.append(("send_photo", (caption or "")[:60])); return self._new("photo", caption=caption, markup=reply_markup)
    async def edit_message_media(self, chat_id, message_id, media, reply_markup=None):
        m = self.msgs[message_id]; assert m.kind == "photo"
        self.photos += 1
        m.caption, m.markup = media.caption, reply_markup; self.log.append(("edit_media", (media.caption or "")[:60]))
    async def edit_message_caption(self, chat_id, message_id, caption, parse_mode=None, reply_markup=None):
        m = self.msgs[message_id]; m.caption, m.markup = caption, reply_markup; self.log.append(("edit_caption", caption[:40]))
    async def edit_message_text(self, text, chat_id, message_id, parse_mode=None, reply_markup=None):
        m = self.msgs[message_id]; assert m.kind == "text", "edit_text on photo"
        m.text, m.markup = text, reply_markup; self.log.append(("edit_text", text[:40]))
    async def delete_message(self, chat_id, message_id):
        self.msgs.pop(message_id, None); self.log.append(("delete", message_id))
    async def edit_message_reply_markup(self, **kw): pass

USER = SimpleNamespace(id=4242, username="tester", first_name="Тест")
CHAT = SimpleNamespace(id=4242, type="private")
bot = FakeBot()
ctx = SimpleNamespace(bot=bot)

def upd_cb(data, msg_id=None):
    async def answer(text=None):
        if text: bot.log.append(("answer", text))
    async def edit_markup(reply_markup=None): pass
    q = SimpleNamespace(data=data, answer=answer, edit_message_reply_markup=edit_markup)
    return SimpleNamespace(callback_query=q, effective_user=USER, effective_chat=CHAT, message=None)

def upd_text(text):
    bot.mid += 1
    async def delete(): pass
    m = SimpleNamespace(text=text, message_id=bot.mid, delete=delete)
    return SimpleNamespace(message=m, effective_user=USER, effective_chat=CHAT, callback_query=None)

def current():
    att = db.active_attempt(USER.id)
    return att, (json.loads(att["state"]) if att else None)

def buttons(msg):
    if not msg or not msg.markup: return []
    return [b.callback_data for row in msg.markup.inline_keyboard for b in row]

async def wait_phase(phases, timeout=10):
    t = time.time()
    while time.time() - t < timeout:
        att, st = current()
        if st and st["phase"] in phases: return att, st
        await asyncio.sleep(0.02)
    raise AssertionError(f"phase not reached: {phases}, now {st and st['phase']}")

