"""SQLite storage: users, attempts (with the full test state as JSON) and every response.

Responses keep the item's features and parameters: with enough data they allow re-calibrating
item difficulties and norms (see METHODOLOGY.md).
"""

import json
import os
import sqlite3
import time
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent / "data.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id     INTEGER PRIMARY KEY,
    first_seen  REAL NOT NULL,
    last_seen   REAL NOT NULL,
    age         INTEGER,
    age_set_at  REAL,
    username    TEXT,
    first_name  TEXT,
    seen_verbal TEXT NOT NULL DEFAULT '[]',
    menu_msg    INTEGER
);
CREATE TABLE IF NOT EXISTS attempts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    mode        TEXT NOT NULL,
    age         INTEGER,
    status      TEXT NOT NULL,              -- active | done | dropped
    started_at  REAL NOT NULL,
    finished_at REAL,
    attempt_no  INTEGER NOT NULL,
    state       TEXT NOT NULL,
    result      TEXT
);
CREATE INDEX IF NOT EXISTS attempts_user ON attempts(user_id, status);
CREATE TABLE IF NOT EXISTS responses (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    attempt_id  INTEGER NOT NULL,
    user_id     INTEGER NOT NULL,
    domain      TEXT NOT NULL,
    idx         INTEGER NOT NULL,
    practice    INTEGER NOT NULL DEFAULT 0,
    item_key    TEXT,
    item        TEXT NOT NULL,
    answer      TEXT,
    correct     INTEGER,
    timed_out   INTEGER NOT NULL DEFAULT 0,
    rt_ms       INTEGER,
    a REAL, b REAL, c REAL,
    created_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS responses_attempt ON responses(attempt_id);
"""

_conn: sqlite3.Connection | None = None


def conn() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        new = not DB_PATH.exists()
        _conn = sqlite3.connect(DB_PATH, isolation_level=None)
        _conn.row_factory = sqlite3.Row
        _conn.execute("PRAGMA journal_mode=WAL")
        _conn.execute("PRAGMA synchronous=NORMAL")
        _conn.executescript(SCHEMA)
        if new:
            os.chmod(DB_PATH, 0o600)
    return _conn


# ---------- users ----------

def touch_user(user_id: int, username: str | None, first_name: str | None) -> sqlite3.Row:
    now = time.time()
    c = conn()
    c.execute("INSERT INTO users(user_id, first_seen, last_seen, username, first_name) VALUES (?,?,?,?,?) "
              "ON CONFLICT(user_id) DO UPDATE SET last_seen=excluded.last_seen, username=excluded.username, "
              "first_name=excluded.first_name", (user_id, now, now, username, first_name))
    return c.execute("SELECT * FROM users WHERE user_id=?", (user_id,)).fetchone()


def get_user(user_id: int) -> sqlite3.Row | None:
    return conn().execute("SELECT * FROM users WHERE user_id=?", (user_id,)).fetchone()


def set_age(user_id: int, age: int) -> None:
    conn().execute("UPDATE users SET age=?, age_set_at=? WHERE user_id=?", (age, time.time(), user_id))


def set_menu_msg(user_id: int, msg_id: int | None) -> None:
    conn().execute("UPDATE users SET menu_msg=? WHERE user_id=?", (msg_id, user_id))


def current_age(user: sqlite3.Row) -> int | None:
    """Age stored earlier, grown by the time passed since then."""
    if user is None or user["age"] is None:
        return None
    return int(user["age"] + (time.time() - (user["age_set_at"] or time.time())) / (365.25 * 86400))


def seen_verbal(user_id: int) -> list[str]:
    row = get_user(user_id)
    return json.loads(row["seen_verbal"]) if row else []


def add_seen_verbal(user_id: int, ids: list[str]) -> None:
    seen = seen_verbal(user_id)
    seen = (seen + [i for i in ids if i not in seen])[-300:]
    conn().execute("UPDATE users SET seen_verbal=? WHERE user_id=?", (json.dumps(seen), user_id))


# ---------- attempts ----------

def create_attempt(user_id: int, mode: str, age: int, state: dict) -> int:
    c = conn()
    n = c.execute("SELECT COUNT(*) FROM attempts WHERE user_id=? AND status='done'", (user_id,)).fetchone()[0]
    cur = c.execute("INSERT INTO attempts(user_id, mode, age, status, started_at, attempt_no, state) "
                    "VALUES (?,?,?,?,?,?,?)", (user_id, mode, age, "active", time.time(), n + 1, json.dumps(state)))
    return cur.lastrowid


def active_attempt(user_id: int) -> sqlite3.Row | None:
    return conn().execute("SELECT * FROM attempts WHERE user_id=? AND status='active' ORDER BY id DESC LIMIT 1",
                          (user_id,)).fetchone()


def get_attempt(attempt_id: int, user_id: int) -> sqlite3.Row | None:
    return conn().execute("SELECT * FROM attempts WHERE id=? AND user_id=?", (attempt_id, user_id)).fetchone()


def all_active() -> list[sqlite3.Row]:
    return conn().execute("SELECT * FROM attempts WHERE status='active'").fetchall()


def save_state(attempt_id: int, state: dict) -> None:
    conn().execute("UPDATE attempts SET state=? WHERE id=?", (json.dumps(state), attempt_id))


def finish_attempt(attempt_id: int, state: dict, result: dict) -> None:
    conn().execute("UPDATE attempts SET status='done', finished_at=?, state=?, result=? WHERE id=?",
                   (time.time(), json.dumps(state), json.dumps(result), attempt_id))


def drop_attempt(attempt_id: int) -> None:
    conn().execute("UPDATE attempts SET status='dropped', finished_at=? WHERE id=?", (time.time(), attempt_id))


def finished_attempts(user_id: int, limit: int = 20) -> list[sqlite3.Row]:
    return conn().execute("SELECT * FROM attempts WHERE user_id=? AND status='done' ORDER BY id DESC LIMIT ?",
                          (user_id, limit)).fetchall()


def expire_old(max_age_s: float) -> int:
    cur = conn().execute("UPDATE attempts SET status='dropped', finished_at=? WHERE status='active' AND started_at<?",
                         (time.time(), time.time() - max_age_s))
    return cur.rowcount


# ---------- responses ----------

def add_response(attempt_id: int, user_id: int, domain: str, idx: int, practice: bool, item: dict,
                 answer: str | None, correct: bool | None, timed_out: bool, rt_ms: int | None,
                 state: dict | None = None) -> None:
    """Store a response; with `state` — in one transaction with the attempt state that counts it."""
    c = conn()
    c.execute("BEGIN")
    try:
        c.execute(
            "INSERT INTO responses(attempt_id, user_id, domain, idx, practice, item_key, item, answer, correct, "
            "timed_out, rt_ms, a, b, c, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (attempt_id, user_id, domain, idx, int(practice), item.get("key") or item.get("id"),
             json.dumps(item, ensure_ascii=False), answer, None if correct is None else int(correct),
             int(timed_out), rt_ms, item.get("a"), item.get("b"), item.get("c"), time.time()))
        if state is not None:
            c.execute("UPDATE attempts SET state=? WHERE id=?", (json.dumps(state), attempt_id))
        c.execute("COMMIT")
    except BaseException:
        c.execute("ROLLBACK")
        raise


# ---------- stats (admin) ----------

def stats() -> dict:
    c = conn()
    q = lambda sql, *a: c.execute(sql, a).fetchone()[0]  # noqa: E731
    day = time.time() - 86400
    return {
        "users": q("SELECT COUNT(*) FROM users"),
        "users_day": q("SELECT COUNT(*) FROM users WHERE last_seen>?", day),
        "started": q("SELECT COUNT(*) FROM attempts"),
        "done": q("SELECT COUNT(*) FROM attempts WHERE status='done'"),
        "done_day": q("SELECT COUNT(*) FROM attempts WHERE status='done' AND finished_at>?", day),
        "active": q("SELECT COUNT(*) FROM attempts WHERE status='active'"),
        "responses": q("SELECT COUNT(*) FROM responses WHERE practice=0"),
    }


def domain_stats() -> list[sqlite3.Row]:
    """Observed vs expected accuracy per domain (a first check of the difficulty priors)."""
    return conn().execute(
        "SELECT domain, COUNT(*) n, AVG(correct) acc, AVG(b) mean_b FROM responses WHERE practice=0 "
        "GROUP BY domain ORDER BY domain").fetchall()
