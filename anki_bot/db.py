"""PostgreSQL storage (asyncpg). Every query is scoped by the Telegram user id."""

from datetime import datetime, timedelta

import asyncpg

import srs

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id                BIGINT PRIMARY KEY,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    notify            BOOLEAN NOT NULL DEFAULT TRUE,
    last_notified_at  TIMESTAMPTZ,
    notify_ignored    INT NOT NULL DEFAULT 0,
    snooze_until      TIMESTAMPTZ,
    screen_msg_id     BIGINT,
    restart_msg_id    BIGINT
);
CREATE TABLE IF NOT EXISTS decks (
    id           SERIAL PRIMARY KEY,
    user_id      BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name         TEXT NOT NULL,
    emoji        TEXT NOT NULL DEFAULT '📘',
    new_per_day  INT NOT NULL DEFAULT 20,
    retention    REAL NOT NULL DEFAULT 0.9,
    reverse      BOOLEAN NOT NULL DEFAULT FALSE,
    typing       BOOLEAN NOT NULL DEFAULT FALSE,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS decks_user ON decks(user_id);
CREATE TABLE IF NOT EXISTS notes (
    id          SERIAL PRIMARY KEY,
    deck_id     INT NOT NULL REFERENCES decks(id) ON DELETE CASCADE,
    front       TEXT NOT NULL,
    back        TEXT NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS notes_deck ON notes(deck_id);
CREATE TABLE IF NOT EXISTS cards (
    id           SERIAL PRIMARY KEY,
    note_id      INT NOT NULL REFERENCES notes(id) ON DELETE CASCADE,
    deck_id      INT NOT NULL REFERENCES decks(id) ON DELETE CASCADE,
    reverse      BOOLEAN NOT NULL DEFAULT FALSE,
    state        SMALLINT NOT NULL DEFAULT 1,
    step         SMALLINT DEFAULT 0,
    stability    DOUBLE PRECISION,
    difficulty   DOUBLE PRECISION,
    due          TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_review  TIMESTAMPTZ,
    reps         INT NOT NULL DEFAULT 0,
    lapses       INT NOT NULL DEFAULT 0,
    suspended    BOOLEAN NOT NULL DEFAULT FALSE,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (note_id, reverse)
);
CREATE INDEX IF NOT EXISTS cards_deck_due ON cards(deck_id, due);
CREATE TABLE IF NOT EXISTS reviews (
    id               BIGSERIAL PRIMARY KEY,
    card_id          INT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
    deck_id          INT NOT NULL REFERENCES decks(id) ON DELETE CASCADE,
    user_id          BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    rating           SMALLINT NOT NULL,
    reviewed_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    duration_ms      INT,
    state_before     SMALLINT NOT NULL,
    was_new          BOOLEAN NOT NULL,
    retrievability   REAL,
    stability_after  DOUBLE PRECISION,
    difficulty_after DOUBLE PRECISION,
    due_after        TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS reviews_user_time ON reviews(user_id, reviewed_at);
CREATE INDEX IF NOT EXISTS reviews_card ON reviews(card_id);
-- added later: example/comment shown under the answer, source catalog deck, overall daily limit of new cards
ALTER TABLE notes ADD COLUMN IF NOT EXISTS extra TEXT NOT NULL DEFAULT '';
ALTER TABLE decks ADD COLUMN IF NOT EXISTS source TEXT;
ALTER TABLE users ADD COLUMN IF NOT EXISTS new_per_day INT NOT NULL DEFAULT 20;
-- "more new cards" taken on top of the daily limits, valid for one study day
ALTER TABLE users ADD COLUMN IF NOT EXISTS extra_new INT NOT NULL DEFAULT 0;
ALTER TABLE users ADD COLUMN IF NOT EXISTS extra_new_day DATE;
-- how many cards of the source catalog deck were copied: cards appended to the catalog later are synced,
-- cards the user deleted are not brought back
ALTER TABLE decks ADD COLUMN IF NOT EXISTS source_cards INT;
-- 2026-11-01: one forgetting curve per word. Its other direction (translation → word) is not a card of its
-- own any more: once the word holds for a few days its reviews become harder (srs.production); decks.reverse
-- turns that on. Reverse cards made before are merged into their words: their answers stay in the history as
-- production answers, the word keeps the memory state of its main card.
ALTER TABLE cards ADD COLUMN IF NOT EXISTS prod BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE reviews ADD COLUMN IF NOT EXISTS prod BOOLEAN NOT NULL DEFAULT FALSE;
UPDATE cards f SET state = r.state, step = r.step, stability = r.stability, difficulty = r.difficulty,
       due = r.due, last_review = r.last_review, reps = r.reps, lapses = r.lapses
  FROM cards r WHERE r.reverse AND NOT f.reverse AND r.note_id = f.note_id AND f.reps = 0 AND r.reps > 0;
UPDATE reviews v SET card_id = f.id, prod = TRUE, was_new = FALSE
  FROM cards r JOIN cards f ON f.note_id = r.note_id AND NOT f.reverse
  WHERE v.card_id = r.id AND r.reverse;
DELETE FROM cards WHERE reverse;
-- study sessions live here: an unfinished one survives restarts and goes on the same day
CREATE TABLE IF NOT EXISTS study_sessions (
    id              BIGSERIAL PRIMARY KEY,
    user_id         BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    scope           INT NOT NULL DEFAULT 0,
    reviews_only    BOOLEAN NOT NULL DEFAULT FALSE,
    started_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    ended_at        TIMESTAMPTZ,
    card_id         INT,
    card_msg_id     BIGINT,
    shown_at        TIMESTAMPTZ,
    undo            JSONB,
    paused          BOOLEAN NOT NULL DEFAULT FALSE,
    nudged          BOOLEAN NOT NULL DEFAULT FALSE,
    summary_msg_id  BIGINT
);
CREATE INDEX IF NOT EXISTS study_sessions_user ON study_sessions(user_id, id);
CREATE INDEX IF NOT EXISTS study_sessions_open ON study_sessions(last_at) WHERE ended_at IS NULL;
ALTER TABLE reviews ADD COLUMN IF NOT EXISTS session_id BIGINT;
CREATE INDEX IF NOT EXISTS reviews_session ON reviews(session_id);
-- when "learn new" was pressed: from then on new words go first in this session
ALTER TABLE study_sessions ADD COLUMN IF NOT EXISTS new_first_at TIMESTAMPTZ;
-- voice: language of the front side for 🔊 ('' = off, NULL = not chosen yet), voice message last sent,
-- Telegram file ids of speech already generated
ALTER TABLE decks ADD COLUMN IF NOT EXISTS lang TEXT;
ALTER TABLE users ADD COLUMN IF NOT EXISTS voice_msg_id BIGINT;
CREATE TABLE IF NOT EXISTS voice_cache (
    key         TEXT PRIMARY KEY,
    file_id     TEXT NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- personal FSRS parameters fitted to the user's own answers, and how many answers they were fitted on
ALTER TABLE users ADD COLUMN IF NOT EXISTS fsrs_params DOUBLE PRECISION[];
ALTER TABLE users ADD COLUMN IF NOT EXISTS fsrs_reviews INT;
"""

pool: asyncpg.Pool | None = None

CARD_COLS = "c.id, c.note_id, c.deck_id, c.reverse, c.state, c.step, c.stability, c.difficulty, c.due, " \
            "c.last_review, c.reps, c.lapses, c.suspended, c.prod"
CARD_FULL = f"""
    SELECT {CARD_COLS}, n.front AS note_front, n.back AS note_back, n.extra, n.front, n.back,
           d.name AS deck_name, d.emoji AS deck_emoji, d.retention, d.typing, d.user_id,
           d.reverse AS deck_reverse, d.lang, u.fsrs_params AS params
    FROM cards c JOIN notes n ON n.id = c.note_id JOIN decks d ON d.id = c.deck_id JOIN users u ON u.id = d.user_id
"""


async def connect(dsn: str) -> None:
    global pool
    pool = await asyncpg.create_pool(dsn, min_size=1, max_size=5)
    async with pool.acquire() as con:
        await con.execute(SCHEMA)


async def close() -> None:
    if pool:
        await pool.close()


# ---------- users ----------

async def ensure_user(uid: int):
    await pool.execute("INSERT INTO users (id) VALUES ($1) ON CONFLICT DO NOTHING", uid)
    return await pool.fetchrow("SELECT * FROM users WHERE id = $1", uid)


async def get_user(uid: int):
    return await pool.fetchrow("SELECT * FROM users WHERE id = $1", uid)


async def set_user(uid: int, **fields) -> None:
    keys = list(fields)
    sets = ", ".join(f"{k} = ${i + 2}" for i, k in enumerate(keys))
    await pool.execute(f"UPDATE users SET {sets} WHERE id = $1", uid, *[fields[k] for k in keys])


async def all_users():
    return await pool.fetch("SELECT * FROM users")


# ---------- decks ----------

async def decks_overview(uid: int, now: datetime):
    """Decks with card counts and today's queue sizes."""
    ds, de = srs.day_start(now), srs.day_end(now)
    return await pool.fetch(
        """
        SELECT d.*,
          count(c.id) AS total,
          count(c.id) FILTER (WHERE NOT c.suspended AND c.reps = 0) AS new,
          count(c.id) FILTER (WHERE NOT c.suspended AND c.reps = 0) AS new_ready,
          count(c.id) FILTER (WHERE NOT c.suspended AND c.reps > 0 AND c.state IN (1, 3)) AS learning,
          count(c.id) FILTER (WHERE NOT c.suspended AND c.state = 2) AS review,
          count(c.id) FILTER (WHERE NOT c.suspended AND c.state = 2 AND c.stability >= $4) AS mature,
          count(c.id) FILTER (WHERE c.suspended) AS suspended,
          count(c.id) FILTER (WHERE NOT c.suspended AND c.lapses >= $5) AS leeches,
          count(c.id) FILTER (WHERE NOT c.suspended AND c.state = 2 AND c.due < $3) AS due_review,
          count(c.id) FILTER (WHERE NOT c.suspended AND c.reps > 0 AND c.state IN (1, 3) AND c.due < $3)
              AS due_learning,
          (SELECT count(*) FROM reviews r WHERE r.deck_id = d.id AND r.was_new AND r.reviewed_at >= $2)
              AS new_today,
          (SELECT CASE WHEN u.extra_new_day = $6 THEN u.extra_new ELSE 0 END FROM users u WHERE u.id = $1)
              AS extra_new
        FROM decks d LEFT JOIN cards c ON c.deck_id = d.id
        WHERE d.user_id = $1
        GROUP BY d.id ORDER BY d.created_at
        """,
        uid, ds, de, float(srs.MATURE_DAYS), srs.LEECH_LAPSES, srs.day_of(now),
    )


def new_available(d) -> int:
    return max(0, min(d["new_ready"], d["new_per_day"] + d["extra_new"] - d["new_today"]))


async def get_deck(uid: int, deck_id: int):
    return await pool.fetchrow("SELECT * FROM decks WHERE id = $1 AND user_id = $2", deck_id, uid)


async def deck_by_name(uid: int, name: str):
    return await pool.fetchrow("SELECT * FROM decks WHERE user_id = $1 AND lower(name) = lower($2)", uid, name)


async def create_deck(uid: int, name: str, emoji: str, **fields) -> int:
    keys = ["user_id", "name", "emoji"] + list(fields)
    values = [uid, name, emoji] + list(fields.values())
    marks = ", ".join(f"${i + 1}" for i in range(len(keys)))
    return await pool.fetchval(f"INSERT INTO decks ({', '.join(keys)}) VALUES ({marks}) RETURNING id", *values)


async def deck_by_source(uid: int, source: str):
    return await pool.fetchrow("SELECT * FROM decks WHERE user_id = $1 AND source = $2", uid, source)


async def decks_from_source(source: str):
    return await pool.fetch("SELECT * FROM decks WHERE source = $1", source)


async def count_decks(uid: int) -> int:
    return await pool.fetchval("SELECT count(*) FROM decks WHERE user_id = $1", uid)


async def count_notes(uid: int) -> int:
    return await pool.fetchval(
        "SELECT count(*) FROM notes n JOIN decks d ON d.id = n.deck_id WHERE d.user_id = $1", uid)


async def new_left_today(uid: int, now: datetime) -> int:
    """What is left of the user's overall daily limit of new cards (on top of each deck's own limit)."""
    row = await pool.fetchrow(
        """SELECT u.new_per_day + CASE WHEN u.extra_new_day = $3 THEN u.extra_new ELSE 0 END
                  - (SELECT count(*) FROM reviews r WHERE r.user_id = u.id AND r.was_new
                     AND r.reviewed_at >= $2) AS left FROM users u WHERE u.id = $1""",
        uid, srs.day_start(now), srs.day_of(now))
    return max(0, row["left"]) if row else 0


async def add_extra_new(uid: int, now: datetime, n: int) -> None:
    """Allow n more new cards today, on top of the overall and every deck's daily limit."""
    await pool.execute(
        """UPDATE users SET extra_new = CASE WHEN extra_new_day = $2 THEN extra_new ELSE 0 END + $3,
                            extra_new_day = $2 WHERE id = $1""", uid, srs.day_of(now), n)


async def update_deck(uid: int, deck_id: int, **fields) -> None:
    keys = list(fields)
    sets = ", ".join(f"{k} = ${i + 3}" for i, k in enumerate(keys))
    await pool.execute(f"UPDATE decks SET {sets} WHERE id = $1 AND user_id = $2",
                       deck_id, uid, *[fields[k] for k in keys])


async def delete_deck(uid: int, deck_id: int) -> None:
    await pool.execute("DELETE FROM decks WHERE id = $1 AND user_id = $2", deck_id, uid)


async def set_reverse(uid: int, deck_id: int, on: bool) -> None:
    """Harder reviews (translation → word) for the words of this deck that already hold well."""
    await pool.execute("UPDATE decks SET reverse = $3 WHERE id = $1 AND user_id = $2", deck_id, uid, on)


# ---------- notes and cards ----------

async def add_notes(deck, pairs: list[tuple]) -> tuple[list[tuple[str, str]], list[str]]:
    """Add cards (front, back[, extra]) to a deck; returns (added (front, back), duplicate fronts)."""
    added, dups = [], []
    async with pool.acquire() as con, con.transaction():
        existing = {r["f"] for r in await con.fetch(
            "SELECT lower(front) AS f FROM notes WHERE deck_id = $1", deck["id"])}
        for item in pairs:
            front, back, extra = (tuple(item) + ("",))[:3]
            if front.lower() in existing:
                dups.append(front)
                continue
            existing.add(front.lower())
            note_id = await con.fetchval(
                "INSERT INTO notes (deck_id, front, back, extra) VALUES ($1, $2, $3, $4) RETURNING id",
                deck["id"], front, back, extra or "")
            await con.execute("INSERT INTO cards (note_id, deck_id) VALUES ($1, $2)", note_id, deck["id"])
            added.append((front, back))
    return added, dups


async def get_card(uid: int, card_id: int):
    return await pool.fetchrow(CARD_FULL + " WHERE c.id = $1 AND d.user_id = $2", card_id, uid)


async def list_cards(uid: int, deck_id: int, offset: int, limit: int):
    rows = await pool.fetch(
        CARD_FULL + " WHERE d.id = $1 AND d.user_id = $2 ORDER BY n.created_at, n.id OFFSET $3 LIMIT $4",
        deck_id, uid, offset, limit)
    total = await pool.fetchval("SELECT count(*) FROM cards WHERE deck_id = $1", deck_id)
    return rows, total


async def search_cards(uid: int, query: str, limit: int = 20):
    like = "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    return await pool.fetch(
        CARD_FULL + " WHERE d.user_id = $1 AND NOT c.reverse AND (n.front ILIKE $2 OR n.back ILIKE $2)"
                    " ORDER BY n.created_at DESC LIMIT $3",
        uid, like, limit)


async def update_note(uid: int, note_id: int, column: str, value: str) -> None:
    assert column in ("front", "back", "extra")
    await pool.execute(
        f"UPDATE notes n SET {column} = $3 FROM decks d WHERE n.id = $1 AND d.id = n.deck_id AND d.user_id = $2",
        note_id, uid, value)


async def set_suspended(uid: int, card_id: int, value: bool) -> None:
    await pool.execute(
        "UPDATE cards c SET suspended = $3 FROM decks d WHERE c.id = $1 AND d.id = c.deck_id AND d.user_id = $2",
        card_id, uid, value)


async def reset_card(uid: int, card_id: int) -> None:
    await pool.execute(
        """UPDATE cards c SET state = 1, step = 0, stability = NULL, difficulty = NULL, due = now(),
                  last_review = NULL, reps = 0, lapses = 0, prod = FALSE
           FROM decks d WHERE c.id = $1 AND d.id = c.deck_id AND d.user_id = $2""", card_id, uid)


async def delete_note(uid: int, note_id: int) -> None:
    await pool.execute("DELETE FROM notes n USING decks d WHERE n.id = $1 AND d.id = n.deck_id AND d.user_id = $2",
                       note_id, uid)


async def card_history(card_id: int, limit: int = 20):
    rows = await pool.fetch(
        "SELECT rating, reviewed_at, prod FROM reviews WHERE card_id = $1 ORDER BY reviewed_at DESC LIMIT $2",
        card_id, limit)
    return list(reversed(rows))


# ---------- study queue ----------

SCOPE = "d.user_id = $1 AND ($2 = 0 OR d.id = $2) AND NOT c.suspended"


async def queue_counts(uid: int, scope: int, now: datetime, reviews_only: bool = False) -> dict:
    """How many cards are left for today in this scope."""
    decks = [d for d in await decks_overview(uid, now) if scope in (0, d["id"])]
    learn_now = await pool.fetchval(
        f"SELECT count(*) FROM cards c JOIN decks d ON d.id = c.deck_id "
        f"WHERE {SCOPE} AND c.reps > 0 AND c.state IN (1, 3) AND c.due <= $3",
        uid, scope, now + srs.LEARN_AHEAD)
    new = 0 if reviews_only else min(sum(new_available(d) for d in decks), await new_left_today(uid, now))
    return {
        "review": sum(d["due_review"] for d in decks),
        "learning": learn_now,
        "learning_today": sum(d["due_learning"] for d in decks),
        "new": new,
    }


async def next_card(uid: int, scope: int, now: datetime, exclude: int = 0, reviews_only: bool = False,
                    new_first_at: datetime | None = None):
    """Pick the next card to show:
    1. learning/relearning steps that are due now (short-term memory is fragile — they go first);
    2. due reviews, the most forgotten first — a short session must not leave them for new words;
    3. new words, one of every deck in turn, once no review is due (never in a reviews-only session);
    4. learning steps due within LEARN_AHEAD, if nothing else is left.
    `new_first_at` is when the user asked for new words right now: 3 comes first then, after only the steps
    of what was answered since that moment; steps left from before and reviews wait for the new words to end.
    `exclude` is the card just answered: it never comes back immediately (the session ends instead and
    the user gets a nudge when its step is due)."""

    async def learning(since: datetime | None = None):
        return await pool.fetchrow(
            CARD_FULL + f""" WHERE {SCOPE} AND c.reps > 0 AND c.state IN (1, 3) AND c.due <= $3 AND c.id <> $4
                AND ($5::timestamptz IS NULL OR c.last_review >= $5) ORDER BY c.due LIMIT 1""",
            uid, scope, now, exclude, since)

    async def asked_steps():
        return await learning(new_first_at)

    async def review():
        # elapsed time / stability orders by recall probability, whatever the curve's decay
        return await pool.fetchrow(
            CARD_FULL + f""" WHERE {SCOPE} AND c.state = 2 AND c.due < $3 AND c.id <> $4
                ORDER BY extract(epoch FROM ($5 - c.last_review)) / greatest(c.stability, 0.01) DESC LIMIT 1""",
            uid, scope, srs.day_end(now), exclude, now)

    async def new():
        if reviews_only or not await new_left_today(uid, now):
            return None
        decks = [d["id"] for d in await decks_overview(uid, now) if scope in (0, d["id"]) and new_available(d) > 0]
        if not decks:
            return None
        return await pool.fetchrow(
            CARD_FULL + f""" WHERE {SCOPE} AND c.reps = 0 AND c.deck_id = ANY($3::int[]) AND c.id <> $4
                -- the i-th word of every deck before the (i+1)-th of any: decks are learned in parallel
                ORDER BY n.id - (SELECT min(m.id) FROM notes m WHERE m.deck_id = c.deck_id), c.deck_id
                LIMIT 1""",
            uid, scope, decks, exclude)

    for pick in (asked_steps, new, learning, review) if new_first_at else (learning, review, new):
        if card := await pick():
            return card

    return await pool.fetchrow(
        CARD_FULL + f" WHERE {SCOPE} AND c.reps > 0 AND c.state IN (1, 3) AND c.due <= $3 AND c.id <> $4"
                    " ORDER BY c.due LIMIT 1",
        uid, scope, now + srs.LEARN_AHEAD, exclude)


async def next_learning_due(uid: int, now: datetime):
    """When the next learning step becomes due today (for a one-off reminder after a session)."""
    return await pool.fetchrow(
        """SELECT min(c.due) AS due, count(*) AS n FROM cards c JOIN decks d ON d.id = c.deck_id
           WHERE d.user_id = $1 AND NOT c.suspended AND c.reps > 0 AND c.state IN (1, 3) AND c.due < $2""",
        uid, srs.day_end(now))


async def apply_review(card, out: "srs.Outcome", rating: int, now: datetime, duration_ms: int | None,
                       r_before: float | None, prod: bool, session_id: int | None) -> int:
    """Save the new card state and the review; returns the review id (for undo)."""
    lapse = 1 if rating == 1 and card["state"] == 2 else 0
    async with pool.acquire() as con, con.transaction():
        await con.execute(
            """UPDATE cards SET state = $2, step = $3, stability = $4, difficulty = $5, due = $6,
                      last_review = $7, reps = reps + 1, lapses = lapses + $8, prod = $9 WHERE id = $1""",
            card["id"], out.state, out.step, out.stability, out.difficulty, out.due, now, lapse, prod)
        return await con.fetchval(
            """INSERT INTO reviews (card_id, deck_id, user_id, rating, reviewed_at, duration_ms, state_before,
                   was_new, retrievability, stability_after, difficulty_after, due_after, prod, session_id)
               VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14) RETURNING id""",
            card["id"], card["deck_id"], card["user_id"], rating, now, duration_ms, card["state"],
            card["reps"] == 0, r_before, out.stability, out.difficulty, out.due, prod, session_id)


async def undo_review(uid: int, snapshot: dict, review_id: int) -> None:
    async with pool.acquire() as con, con.transaction():
        await con.execute(
            """UPDATE cards c SET state = $3, step = $4, stability = $5, difficulty = $6, due = $7,
                      last_review = $8, reps = $9, lapses = $10, prod = $11
               FROM decks d WHERE c.id = $1 AND d.id = c.deck_id AND d.user_id = $2""",
            snapshot["id"], uid, snapshot["state"], snapshot["step"], snapshot["stability"],
            snapshot["difficulty"], snapshot["due"], snapshot["last_review"], snapshot["reps"], snapshot["lapses"],
            bool(snapshot.get("prod")))
        await con.execute("DELETE FROM reviews WHERE id = $1 AND user_id = $2", review_id, uid)


# ---------- study sessions ----------

async def open_session(uid: int):
    """The user's unfinished session (going on or paused), if any."""
    return await pool.fetchrow(
        "SELECT * FROM study_sessions WHERE user_id = $1 AND ended_at IS NULL ORDER BY id DESC LIMIT 1", uid)


async def get_session(sid: int):
    return await pool.fetchrow("SELECT * FROM study_sessions WHERE id = $1", sid)


async def start_session(uid: int, scope: int, reviews_only: bool, new_first: bool, now: datetime):
    """Go on with today's unfinished session of the same scope, or close it and start a new one.
    Returns (session, id of the pause summary of the resumed session — it gets one summary at the end)."""
    async with pool.acquire() as con, con.transaction():
        s = await con.fetchrow(
            "SELECT * FROM study_sessions WHERE user_id = $1 AND ended_at IS NULL ORDER BY id DESC LIMIT 1 FOR UPDATE",
            uid)
        if s and s["scope"] == scope and srs.day_of(s["last_at"]) == srs.day_of(now):
            resumed = await con.fetchrow(
                """UPDATE study_sessions SET reviews_only = $2, paused = FALSE, nudged = FALSE,
                          summary_msg_id = NULL, last_at = $3,
                          new_first_at = CASE WHEN $4 THEN coalesce(new_first_at, $3) END
                   WHERE id = $1 RETURNING *""",
                s["id"], reviews_only, now, new_first)
            return resumed, s["summary_msg_id"]
        if s:
            await con.execute("UPDATE study_sessions SET ended_at = last_at, card_id = NULL WHERE id = $1", s["id"])
        new = await con.fetchrow(
            """INSERT INTO study_sessions (user_id, scope, reviews_only, new_first_at, started_at, last_at)
               VALUES ($1, $2, $3, $4, $5, $5) RETURNING *""",
            uid, scope, reviews_only, now if new_first else None, now)
        return new, None


async def update_session(sid: int, **fields) -> None:
    keys = list(fields)
    sets = ", ".join(f"{k} = ${i + 2}" for i, k in enumerate(keys))
    await pool.execute(f"UPDATE study_sessions SET {sets} WHERE id = $1", sid, *[fields[k] for k in keys])


async def end_session(sid: int, at: datetime) -> None:
    await pool.execute(
        "UPDATE study_sessions SET ended_at = $2, card_id = NULL WHERE id = $1 AND ended_at IS NULL", sid, at)


async def session_stats(sid: int):
    """Answers of a session: how many, how many recalled, time spent (an answer counts at most 2 minutes)."""
    return await pool.fetchrow(
        """SELECT count(*) AS n, count(*) FILTER (WHERE rating > 1) AS ok,
                  coalesce(sum(least(duration_ms, 120000)), 0) AS ms
           FROM reviews WHERE session_id = $1""", sid)


async def idle_sessions(cutoff: datetime):
    """Unfinished sessions nobody touched since `cutoff`, not paused yet."""
    return await pool.fetch(
        "SELECT * FROM study_sessions WHERE ended_at IS NULL AND NOT paused AND last_at < $1", cutoff)


async def sessions_to_nudge(now: datetime, idle: timedelta, window: timedelta):
    """The latest session of each user — paused, or finished within `window` — with learning steps due now
    and no nudge yet. For a finished session only the steps that came due after it ended count: the user
    chose to stop with the others."""
    return await pool.fetch(
        """SELECT s.*, (SELECT count(*) FROM cards c JOIN decks d ON d.id = c.deck_id
                        WHERE d.user_id = s.user_id AND (s.scope = 0 OR d.id = s.scope) AND NOT c.suspended
                          AND c.reps > 0 AND c.state IN (1, 3) AND c.due <= $1
                          AND (s.ended_at IS NULL OR c.due > s.ended_at)) AS waiting
           FROM study_sessions s
           WHERE NOT s.nudged AND s.last_at < $2
             AND ((s.ended_at IS NULL AND s.paused) OR s.ended_at > $3)
             AND NOT EXISTS (SELECT 1 FROM study_sessions o WHERE o.user_id = s.user_id AND o.id > s.id)""",
        now, now - idle, now - window)


async def close_stale_sessions(cutoff: datetime) -> None:
    """Unfinished sessions untouched since `cutoff` end where they stopped (their answers stay theirs)."""
    await pool.execute(
        "UPDATE study_sessions SET ended_at = last_at, card_id = NULL WHERE ended_at IS NULL AND last_at < $1",
        cutoff)


# ---------- statistics ----------

STUDY_DAY = f"date((reviewed_at AT TIME ZONE '{srs.TZ.key}') - interval '{srs.ROLLOVER_HOUR} hours')"  # srs.day_of


async def daily_activity(uid: int, now: datetime, days: int):
    """{study day: number of reviews} for the last `days` days."""
    since = srs.day_start(now) - timedelta(days=days - 1)
    rows = await pool.fetch("SELECT reviewed_at FROM reviews WHERE user_id = $1 AND reviewed_at >= $2", uid, since)
    out: dict = {}
    for r in rows:
        d = srs.day_of(r["reviewed_at"])
        out[d] = out.get(d, 0) + 1
    return out


async def daily_words(uid: int):
    """Words per study day, latest first, days with nothing to count left out. `learned`: the word went through
    its learning steps, which bring it back within minutes, and got scheduled days ahead. `reviewed`: a word
    learned earlier was answered, however many times. A word still on its steps counts in neither.
    A learning answer with `prod` is the other direction of a word from before 2026-11-01, then a card of its
    own: it was learned already, so that is a review."""
    return await pool.fetch(
        f"""SELECT day, count(DISTINCT card_id) FILTER (WHERE NOT review) AS learned,
                   count(DISTINCT card_id) FILTER (WHERE review) AS reviewed
            FROM (SELECT card_id, {STUDY_DAY} AS day, state_before <> 1 OR prod AS review FROM reviews
                  WHERE user_id = $1
                    AND (state_before <> 1 OR prod OR due_after > reviewed_at + interval '1 hour')) t
            GROUP BY day ORDER BY day DESC""", uid)


async def streak(uid: int, now: datetime) -> tuple[int, int]:
    """(current streak, best streak) in study days."""
    rows = await pool.fetch(f"SELECT DISTINCT {STUDY_DAY} AS d FROM reviews WHERE user_id = $1 ORDER BY d", uid)
    days = [r["d"] for r in rows]
    if not days:
        return 0, 0
    best = run = 1
    for a, b in zip(days, days[1:]):
        run = run + 1 if (b - a).days == 1 else 1
        best = max(best, run)
    today = srs.day_of(now)
    current = 0
    if (today - days[-1]).days <= 1:
        current = 1
        for a, b in zip(reversed(days[:-1]), reversed(days[1:])):
            if (b - a).days != 1:
                break
            current += 1
    return current, best


async def today_stats(uid: int, now: datetime):
    return await pool.fetchrow(
        """SELECT count(*) AS n, count(*) FILTER (WHERE rating > 1) AS ok,
                  coalesce(sum(least(duration_ms, 120000)), 0) AS ms
           FROM reviews WHERE user_id = $1 AND reviewed_at >= $2""", uid, srs.day_start(now))


async def true_retention(uid: int, now: datetime, days: int = 30, deck_id: int = 0):
    """Share of review-state cards recalled (not 'Again') — the real retention to compare with the target."""
    return await pool.fetchrow(
        """SELECT count(*) AS n, count(*) FILTER (WHERE rating > 1) AS ok FROM reviews
           WHERE user_id = $1 AND state_before = 2 AND reviewed_at >= $2 AND ($3 = 0 OR deck_id = $3)""",
        uid, now - timedelta(days=days), deck_id)


async def forecast(uid: int, now: datetime, days: int = 7, deck_id: int = 0) -> list[tuple]:
    """[(study day, reviews due that day)] for the next `days` days (today includes the overdue ones)."""
    rows = await pool.fetch(
        """SELECT c.due FROM cards c JOIN decks d ON d.id = c.deck_id
           WHERE d.user_id = $1 AND ($2 = 0 OR d.id = $2) AND NOT c.suspended AND c.state = 2 AND c.due < $3""",
        uid, deck_id, srs.day_start(now) + timedelta(days=days))
    today = srs.day_of(now)
    counts = {today + timedelta(days=i): 0 for i in range(days)}
    for r in rows:
        d = max(today, srs.day_of(r["due"]))
        if d in counts:
            counts[d] += 1
    return sorted(counts.items())


async def memory_cards(uid: int, deck_id: int = 0):
    """Stability and last review of every studied card, to compute the average current recall."""
    return await pool.fetch(
        """SELECT c.stability, c.last_review FROM cards c JOIN decks d ON d.id = c.deck_id
           WHERE d.user_id = $1 AND ($2 = 0 OR d.id = $2) AND NOT c.suspended AND c.reps > 0
             AND c.stability IS NOT NULL""", uid, deck_id)


async def is_beginner(uid: int) -> bool:
    """Fewer than 3 answers so far: show hints on the study screen (after that they're just noise)."""
    return await pool.fetchval(
        "SELECT count(*) < 3 FROM (SELECT 1 FROM reviews WHERE user_id = $1 LIMIT 3) t", uid)


async def prod_reviews(uid: int) -> int:
    """Harder reviews (translation → word) answered so far, up to 3: the first ones get a hint."""
    return await pool.fetchval(
        "SELECT count(*) FROM (SELECT 1 FROM reviews WHERE user_id = $1 AND prod AND session_id IS NOT NULL"
        " LIMIT 3) t", uid)


async def last_review_at(uid: int):
    return await pool.fetchval("SELECT max(reviewed_at) FROM reviews WHERE user_id = $1", uid)


async def review_hours(uid: int, now: datetime) -> list[int]:
    """Local hours of the user's reviews over the last 30 days."""
    rows = await pool.fetch(
        "SELECT reviewed_at FROM reviews WHERE user_id = $1 AND reviewed_at >= $2", uid, now - timedelta(days=30))
    return [r["reviewed_at"].astimezone(srs.TZ).hour for r in rows]


async def due_for_notification(uid: int, now: datetime):
    """Overdue cards (reviews due today and learning steps already due) with their memory parameters."""
    return await pool.fetch(
        """SELECT c.state, c.stability, c.last_review, c.due, d.retention FROM cards c JOIN decks d ON d.id = c.deck_id
           WHERE d.user_id = $1 AND NOT c.suspended AND c.reps > 0
             AND ((c.state = 2 AND c.due < $2) OR (c.state IN (1, 3) AND c.due <= $3))""",
        uid, srs.day_end(now), now)


# ---------- voice ----------

async def voice_file(key: str) -> str | None:
    return await pool.fetchval("SELECT file_id FROM voice_cache WHERE key = $1", key)


async def save_voice(key: str, file_id: str) -> None:
    await pool.execute(
        "INSERT INTO voice_cache (key, file_id) VALUES ($1, $2) ON CONFLICT (key) DO UPDATE SET file_id = $2",
        key, file_id)


# ---------- personal FSRS parameters ----------

async def users_for_optimization(min_reviews: int):
    return await pool.fetch(
        """SELECT u.id, u.fsrs_params, u.fsrs_reviews, count(r.id) AS n FROM users u JOIN reviews r ON r.user_id = u.id
           GROUP BY u.id HAVING count(r.id) >= $1""", min_reviews)


async def review_history(uid: int):
    return await pool.fetch(
        "SELECT card_id, rating, reviewed_at, prod, was_new FROM reviews WHERE user_id = $1"
        " ORDER BY card_id, reviewed_at, id", uid)
