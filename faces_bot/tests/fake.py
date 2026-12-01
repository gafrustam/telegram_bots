"""A fake Telegram bot and a scripted player for the scenario tests (no network, a temporary DB)."""
import asyncio, json, os, random, sys, time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ["TELEGRAM_BOT_TOKEN"] = "000:fake"
os.environ["ADMIN_ID"] = "0"
import db
db.DB_PATH = Path("/tmp/faces_bot_test.db")
for suffix in ("", "-wal", "-shm"):
    Path(str(db.DB_PATH) + suffix).unlink(missing_ok=True)
import activity_log
activity_log.LOG_DIR = Path("/tmp/faces_bot_test_logs")
import bot as B
import content, game
from telegram.error import TimedOut

B.RATE_LIMIT = (10**9, 10.0)

# time travel
_shift = 0.0
_real_time = time.time
time.time = lambda: _real_time() + _shift
def travel(seconds):
    global _shift
    _shift += seconds


class Msg:
    def __init__(self, mid, kind, text, markup, photo=None):
        self.message_id, self.kind, self.text, self.markup = mid, kind, text, markup
        self.photo = [SimpleNamespace(file_id=f"fid{mid}")] if kind == "photo" else None
        self.media = photo


class FakeBot:
    def __init__(self):
        self.mid = 100; self.msgs = {}; self.log = []; self.fail_at = None; self.calls = 0; self.lost = False
        self.uploads = 0; self.by_id = 0
    def _tick(self, name, done=None):
        """Fail the call number fail_at: before doing it, or (lost=True) after — the answer got lost."""
        self.calls += 1
        if self.fail_at is not None and self.calls == self.fail_at:
            if self.lost and done:
                done()
            raise TimedOut(f"fake timeout in {name}")
    def _check(self, text, markup, limit=1024):
        assert text is None or len(text) <= limit, len(text)
        for row in (markup.inline_keyboard if markup else []):
            for b in row:
                assert len(b.callback_data.encode()) <= 64, b.callback_data
                assert b.text
    def _new(self, kind, text, markup, photo=None):
        self.mid += 1
        m = Msg(self.mid, kind, text, markup, photo); self.msgs[self.mid] = m
        return m
    async def send_message(self, chat_id, text, parse_mode=None, reply_markup=None):
        self._check(text, reply_markup, 4096)
        made = []
        self._tick("send_message", lambda: made.append(self._new("text", text, reply_markup)))
        self.log.append(("send_text", text[:50]))
        return self._new("text", text, reply_markup)
    async def send_photo(self, chat_id, photo, caption=None, parse_mode=None, reply_markup=None):
        self._check(caption, reply_markup)
        if isinstance(photo, bytes):
            assert len(photo) > 3000; self.uploads += 1
        else:
            assert photo.startswith("fid"); self.by_id += 1
        self._tick("send_photo", lambda: self._new("photo", caption, reply_markup, photo))
        self.log.append(("send_photo", (caption or "")[:50]))
        return self._new("photo", caption, reply_markup, photo)
    async def edit_message_media(self, chat_id, message_id, media, reply_markup=None):
        m = self.msgs[message_id]; assert m.kind == "photo", "edit_media on a text message"
        self._check(media.caption, reply_markup)
        raw = media.media
        data = raw if isinstance(raw, str) else raw.input_file_content
        if isinstance(data, bytes): self.uploads += 1
        else: self.by_id += 1
        def apply():
            m.text, m.markup, m.media = media.caption, reply_markup, data
            m.photo = [SimpleNamespace(file_id=f"fid{self.mid}x{self.calls}")]
        self._tick("edit_message_media", apply)
        apply(); self.log.append(("edit_media", (media.caption or "")[:50]))
        return m
    async def edit_message_text(self, text, chat_id, message_id, parse_mode=None, reply_markup=None):
        m = self.msgs[message_id]; assert m.kind == "text", "edit_text on a photo"
        self._check(text, reply_markup, 4096)
        def apply(): m.text, m.markup = text, reply_markup
        self._tick("edit_message_text", apply)
        apply(); self.log.append(("edit_text", text[:50]))
        return m
    async def delete_message(self, chat_id, message_id):
        if message_id not in self.msgs:
            from telegram.error import BadRequest
            raise BadRequest("Message to delete not found")
        self._tick("delete_message", lambda: self.msgs.pop(message_id, None))
        self.msgs.pop(message_id, None); self.log.append(("delete", message_id))


class Player:
    def __init__(self, uid=4242):
        self.uid = uid
        self.tg = SimpleNamespace(id=uid, username="tester", first_name="Тест")
        self.chat = SimpleNamespace(id=uid, type="private")
        self.bot = FakeBot()
        self.ctx = SimpleNamespace(bot=self.bot)
        self.toasts = []

    # --- what the user does ---
    async def command(self, text="/start"):
        m = self.bot._new("user", text, None)
        upd = SimpleNamespace(message=SimpleNamespace(text=text, message_id=m.message_id), effective_user=self.tg,
                              effective_chat=self.chat, callback_query=None)
        await B.cmd_start(upd, self.ctx)

    async def say(self, text):
        m = self.bot._new("user", text, None)
        upd = SimpleNamespace(message=SimpleNamespace(text=text, message_id=m.message_id), effective_user=self.tg,
                              effective_chat=self.chat, callback_query=None)
        await B.on_text(upd, self.ctx)

    async def tap(self, data, msg_id=None):
        async def answer(text=None):
            if text: self.toasts.append(text)
        mid = msg_id or self.user["screen_msg"]
        q = SimpleNamespace(data=data, answer=answer, message=SimpleNamespace(message_id=mid))
        upd = SimpleNamespace(callback_query=q, effective_user=self.tg, effective_chat=self.chat, message=None)
        await B.on_button(upd, self.ctx)

    async def tap_label(self, part):
        for label, data in self.buttons():
            if part in label:
                return await self.tap(data)
        raise AssertionError(f"no button «{part}» among {[b[0] for b in self.buttons()]}")

    # --- what the user sees ---
    @property
    def user(self):
        return db.get_user(self.uid)

    @property
    def screen(self):
        return self.bot.msgs.get(self.user["screen_msg"])

    def buttons(self):
        s = self.screen
        return [(b.text, b.callback_data) for row in (s.markup.inline_keyboard if s and s.markup else []) for b in row]

    def bot_messages(self):
        return [m for m in self.bot.msgs.values() if m.kind != "user"]

    def state(self):
        rnd = db.active_round(self.uid)
        return rnd, (json.loads(rnd["state"]) if rnd else None)

    def check_clean(self):
        """Exactly one bot message in the chat (the screen), and nothing left from the user."""
        msgs = list(self.bot.msgs.values())
        assert len(msgs) == 1 and msgs[0].message_id == self.user["screen_msg"], \
            [(m.message_id, m.kind, (m.text or "")[:30]) for m in msgs]

    # --- playing a round to the end; skill = the chance to answer a field right ---
    async def play_round(self, skill=1.0, on_step=None):
        while True:
            rnd, st = self.state()
            if not rnd:
                return
            if on_step: await on_step(self, rnd, st)
            ui = self.user["ui"]
            phase = st["phase"]
            if phase == "lesson":
                await self.tap(f"go:{ui}:")
            elif phase == "learn":
                await self.tap(f"next:{ui}:")
            elif phase == "fix":
                await self.tap(f"ok:{ui}:")
            else:
                q = st["q"]
                p = db.get_person(q["pid"], self.uid)
                right = random.random() < skill
                if q["t"] == "face":
                    k = q["faces"].index(q["pid"])
                    await self.tap(f"a:{ui}:{k if right else (k + 1) % 4}")
                    continue
                step = q["steps"][q["step"]]
                opts = q["opts"].get(step)
                if opts:
                    k = opts.index(p[step])
                    await self.tap(f"a:{ui}:{k if right else (k + 1) % len(opts)}")
                elif not right and random.random() < 0.5:
                    await self.tap(f"dk:{ui}:")
                else:
                    name = p["name"] if right else "Ктото"
                    await self.say(name + (" " + p["surname"] if step == "full" else ""))


def run(coro):
    return asyncio.run(coro)
