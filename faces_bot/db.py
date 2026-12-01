"""SQLite storage: users, the people each user has "met", rounds (state as JSON) and every answer."""

import json
import os
import sqlite3
import time
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent / "data.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id      INTEGER PRIMARY KEY,
    first_seen   REAL NOT NULL,
    last_seen    REAL NOT NULL,
    username     TEXT,
    first_name   TEXT,
    level        INTEGER NOT NULL DEFAULT 1,     -- the level to play next; MAX_LEVEL + 1 = all passed
    stars        TEXT NOT NULL DEFAULT '{}',     -- level -> best stars
    lessons      TEXT NOT NULL DEFAULT '[]',     -- lessons already shown
    view         TEXT NOT NULL DEFAULT 'menu',   -- menu | round | result | progress | method
    view_arg     INTEGER,
    ui           INTEGER NOT NULL DEFAULT 0,     -- grows with every screen: old buttons die
    screen_msg   INTEGER,
    screen_kind  TEXT,
    trash        TEXT NOT NULL DEFAULT '[]',     -- messages to delete that Telegram could not be reached for
    remind       INTEGER NOT NULL DEFAULT 1,
    remind_at    REAL,
    remind_msg   INTEGER,
    remind_miss  INTEGER NOT NULL DEFAULT 0,     -- reminders in a row left unanswered
    streak       INTEGER NOT NULL DEFAULT 0,
    streak_day   TEXT
);
CREATE TABLE IF NOT EXISTS people (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    face        TEXT NOT NULL,
    sex         TEXT NOT NULL,
    name        TEXT NOT NULL,
    surname     TEXT,
    job         TEXT,
    note        TEXT,                            -- the user's own association
    created_at  REAL NOT NULL,
    met         INTEGER NOT NULL DEFAULT 0,      -- shown to the user at least once
    box         INTEGER NOT NULL DEFAULT 0,
    due_at      REAL,
    seen_at     REAL,
    reps        INTEGER NOT NULL DEFAULT 0,
    lapses      INTEGER NOT NULL DEFAULT 0,
    retired     INTEGER NOT NULL DEFAULT 0       -- remembered for good: out of the reviews
);
CREATE INDEX IF NOT EXISTS people_user ON people(user_id, retired, due_at);
CREATE TABLE IF NOT EXISTS rounds (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    kind        TEXT NOT NULL,                   -- level | review
    level       INTEGER,
    status      TEXT NOT NULL,                   -- active | done | dropped
    started_at  REAL NOT NULL,
    updated_at  REAL NOT NULL,
    state       TEXT NOT NULL,
    result      TEXT
);
CREATE INDEX IF NOT EXISTS rounds_user ON rounds(user_id, status);
CREATE TABLE IF NOT EXISTS answers (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    round_id    INTEGER NOT NULL,
    person_id   INTEGER NOT NULL,
    qtype       TEXT NOT NULL,                   -- name | face
    retry       INTEGER NOT NULL DEFAULT 0,
    score       REAL NOT NULL,                   -- 1 right, 0.5 partly, 0 wrong
    answer      TEXT,
    created_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS answers_user ON answers(user_id, created_at);
CREATE TABLE IF NOT EXISTS files (
    face     TEXT PRIMARY KEY,
    file_id  TEXT NOT NULL
);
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


class tx:
    """`with db.tx():` — everything inside is written together or not at all."""

    def __enter__(self):
        conn().execute("BEGIN IMMEDIATE")

    def __exit__(self, exc_type, exc, tb):
        conn().execute("ROLLBACK" if exc_type else "COMMIT")
        return False


# ---------- users ----------

def touch_user(user_id: int, username: str | None, first_name: str | None) -> tuple[sqlite3.Row, bool]:
    """Register the activity. Returns (user, is new)."""
    now = time.time()
    c = conn()
    cur = c.execute("UPDATE users SET last_seen=?, username=?, first_name=?, remind_miss=0 WHERE user_id=?",
                    (now, username, first_name, user_id))
    new = cur.rowcount == 0
    if new:
        c.execute("INSERT INTO users (user_id, first_seen, last_seen, username, first_name) VALUES (?,?,?,?,?)",
                  (user_id, now, now, username, first_name))
    return get_user(user_id), new


def get_user(user_id: int) -> sqlite3.Row | None:
    return conn().execute("SELECT * FROM users WHERE user_id=?", (user_id,)).fetchone()


USER_FIELDS = {"level", "stars", "lessons", "view", "view_arg", "ui", "screen_msg", "screen_kind", "trash", "remind",
               "remind_at", "remind_msg", "remind_miss", "streak", "streak_day"}


def set_user(user_id: int, **fields) -> None:
    assert fields and set(fields) <= USER_FIELDS, fields
    sets = ", ".join(f"{k}=?" for k in fields)
    conn().execute(f"UPDATE users SET {sets} WHERE user_id=?", (*fields.values(), user_id))


def set_view(user_id: int, view: str, arg: int | None = None) -> None:
    """Switch the screen; the buttons of the previous one stop working."""
    conn().execute("UPDATE users SET view=?, view_arg=?, ui=ui+1 WHERE user_id=?", (view, arg, user_id))


def bump_ui(user_id: int) -> None:
    conn().execute("UPDATE users SET ui=ui+1 WHERE user_id=?", (user_id,))


# ---------- people ----------

def add_person(user_id: int, face: str, sex: str, name: str, surname: str | None, job: str | None) -> int:
    cur = conn().execute(
        "INSERT INTO people (user_id, face, sex, name, surname, job, created_at) VALUES (?,?,?,?,?,?,?)",
        (user_id, face, sex, name, surname, job, time.time()))
    return cur.lastrowid


def get_person(person_id: int, user_id: int) -> sqlite3.Row | None:
    return conn().execute("SELECT * FROM people WHERE id=? AND user_id=?", (person_id, user_id)).fetchone()


def get_people(ids: list[int], user_id: int) -> dict[int, sqlite3.Row]:
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    rows = conn().execute(f"SELECT * FROM people WHERE user_id=? AND id IN ({marks})", (user_id, *ids)).fetchall()
    return {r["id"]: r for r in rows}


PERSON_FIELDS = {"note", "met", "box", "due_at", "seen_at", "reps", "lapses", "retired"}


def set_person(person_id: int, user_id: int, **fields) -> None:
    assert fields and set(fields) <= PERSON_FIELDS, fields
    sets = ", ".join(f"{k}=?" for k in fields)
    conn().execute(f"UPDATE people SET {sets} WHERE id=? AND user_id=?", (*fields.values(), person_id, user_id))


def delete_people(ids: list[int], user_id: int) -> None:
    for pid in ids:
        conn().execute("DELETE FROM people WHERE id=? AND user_id=?", (pid, user_id))


def used_faces(user_id: int) -> dict[str, tuple[int, float]]:
    """Faces the user already knows under some name: face -> (retired, created_at)."""
    rows = conn().execute("SELECT face, retired, created_at FROM people WHERE user_id=?", (user_id,)).fetchall()
    return {r["face"]: (r["retired"], r["created_at"]) for r in rows}


def forget_face(user_id: int, face: str) -> None:
    """Free a face for a new person (the pool is finite)."""
    conn().execute("DELETE FROM people WHERE user_id=? AND face=?", (user_id, face))


def due_people(user_id: int, now: float, limit: int, exclude: list[int] = ()) -> list[sqlite3.Row]:
    rows = conn().execute(
        "SELECT * FROM people WHERE user_id=? AND retired=0 AND met=1 AND due_at<=? ORDER BY due_at LIMIT ?",
        (user_id, now, limit + len(exclude))).fetchall()
    return [r for r in rows if r["id"] not in exclude][:limit]


def due_count(user_id: int, now: float) -> int:
    return conn().execute("SELECT COUNT(*) FROM people WHERE user_id=? AND retired=0 AND met=1 AND due_at<=?",
                          (user_id, now)).fetchone()[0]


def next_due(user_id: int) -> float | None:
    return conn().execute("SELECT MIN(due_at) FROM people WHERE user_id=? AND retired=0 AND met=1",
                          (user_id,)).fetchone()[0]


def known_names(user_id: int, sex: str, field: str = "name") -> list[str]:
    assert field in ("name", "surname", "job")
    cond = "" if field == "job" else "AND sex=?"
    args = (user_id,) if field == "job" else (user_id, sex)
    rows = conn().execute(f"SELECT DISTINCT {field} FROM people WHERE user_id=? AND met=1 AND {field} IS NOT NULL "
                          f"{cond}", args).fetchall()
    return [r[0] for r in rows]


def met_people(user_id: int, sex: str, limit: int = 50) -> list[sqlite3.Row]:
    return conn().execute("SELECT * FROM people WHERE user_id=? AND met=1 AND sex=? ORDER BY RANDOM() LIMIT ?",
                          (user_id, sex, limit)).fetchall()


def people_stats(user_id: int, firm_box: int) -> tuple[int, int]:
    """(people met, people remembered firmly)."""
    r = conn().execute("SELECT COUNT(*), COALESCE(SUM(retired=1 OR box>=?), 0) FROM people WHERE user_id=? AND met=1",
                       (firm_box, user_id)).fetchone()
    return r[0], r[1]


# ---------- rounds ----------

def new_round(user_id: int, kind: str, level: int | None, state: dict) -> int:
    now = time.time()
    cur = conn().execute(
        "INSERT INTO rounds (user_id, kind, level, status, started_at, updated_at, state) VALUES (?,?,?,?,?,?,?)",
        (user_id, kind, level, "active", now, now, json.dumps(state, ensure_ascii=False)))
    return cur.lastrowid


def active_round(user_id: int) -> sqlite3.Row | None:
    return conn().execute("SELECT * FROM rounds WHERE user_id=? AND status='active' ORDER BY id DESC LIMIT 1",
                          (user_id,)).fetchone()


def last_level_state(user_id: int) -> dict | None:
    r = conn().execute("SELECT state FROM rounds WHERE user_id=? AND kind='level' ORDER BY id DESC LIMIT 1",
                       (user_id,)).fetchone()
    return json.loads(r[0]) if r else None


def get_round(round_id: int, user_id: int) -> sqlite3.Row | None:
    return conn().execute("SELECT * FROM rounds WHERE id=? AND user_id=?", (round_id, user_id)).fetchone()


def save_round(round_id: int, state: dict) -> None:
    conn().execute("UPDATE rounds SET state=?, updated_at=? WHERE id=?",
                   (json.dumps(state, ensure_ascii=False), time.time(), round_id))


def close_round(round_id: int, status: str, state: dict, result: dict | None = None) -> None:
    conn().execute("UPDATE rounds SET status=?, state=?, result=?, updated_at=? WHERE id=?",
                   (status, json.dumps(state, ensure_ascii=False),
                    json.dumps(result, ensure_ascii=False) if result is not None else None, time.time(), round_id))


def add_answer(user_id: int, round_id: int, person_id: int, qtype: str, retry: bool, score: float,
               answer: str | None) -> None:
    conn().execute(
        "INSERT INTO answers (user_id, round_id, person_id, qtype, retry, score, answer, created_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (user_id, round_id, person_id, qtype, int(retry), score, (answer or "")[:100], time.time()))


def accuracy(user_id: int, since: float) -> tuple[float, int]:
    """(share of right first answers, how many) since the moment."""
    r = conn().execute("SELECT COALESCE(SUM(score), 0), COUNT(*) FROM answers WHERE user_id=? AND retry=0 AND "
                       "created_at>=?", (user_id, since)).fetchone()
    return (r[0] / r[1] if r[1] else 0.0), r[1]


# ---------- photo file ids ----------

def file_id(face: str) -> str | None:
    r = conn().execute("SELECT file_id FROM files WHERE face=?", (face,)).fetchone()
    return r[0] if r else None


def save_file_id(face: str, fid: str) -> None:
    conn().execute("INSERT INTO files (face, file_id) VALUES (?,?) ON CONFLICT(face) DO UPDATE SET file_id=excluded.file_id",
                   (face, fid))


def drop_file_id(face: str) -> None:
    conn().execute("DELETE FROM files WHERE face=?", (face,))


# ---------- reminders, admin ----------

def users_to_remind(now: float, idle: float, max_miss: int) -> list[sqlite3.Row]:
    return conn().execute(
        "SELECT u.*, (SELECT COUNT(*) FROM people p WHERE p.user_id=u.user_id AND p.retired=0 AND p.met=1 "
        "             AND p.due_at<=?) AS due "
        "FROM users u WHERE u.remind=1 AND u.remind_miss<? AND u.last_seen<=? "
        "AND (u.remind_at IS NULL OR u.remind_at<=?) AND due>0 LIMIT 20",
        (now, max_miss, now - idle, now - idle)).fetchall()


def admin_stats(since: float) -> dict:
    c = conn()
    return {
        "users": c.execute("SELECT COUNT(*) FROM users").fetchone()[0],
        "active": c.execute("SELECT COUNT(*) FROM users WHERE last_seen>=?", (since,)).fetchone()[0],
        "rounds": c.execute("SELECT COUNT(*) FROM rounds WHERE status='done' AND updated_at>=?", (since,)).fetchone()[0],
        "people": c.execute("SELECT COUNT(*) FROM people WHERE met=1").fetchone()[0],
        "levels": c.execute("SELECT level, COUNT(*) FROM users GROUP BY level ORDER BY level").fetchall(),
    }
