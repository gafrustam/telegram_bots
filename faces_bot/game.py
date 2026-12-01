"""The game itself, without Telegram: who is in a round, what is asked, how an answer is checked,
when a person comes back for a review. Every function changes the DB only; the bot then shows the state."""

import json
import random
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import content
import db

BOT_DIR = Path(__file__).resolve().parent
FACES_DIR = BOT_DIR / "faces"
try:
    FACES: dict[str, str] = json.loads((FACES_DIR / "faces.json").read_text())      # face id -> "m" | "f"
except OSError:
    FACES = {}
VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")

# A person comes back after: 10 min (not remembered), 20 h, 3, 7, 16, 35, 90 days; then is remembered for good
BOX_GAP = [600, 20 * 3600, 3 * 86400, 7 * 86400, 16 * 86400, 35 * 86400, 90 * 86400]
FIRM_BOX = 3            # survived a 3-day gap: "remembered firmly"
PASS = 0.75             # share of right answers that opens the next level
REVIEW_MAX = 12         # people in one review round
ROUND_TTL = 12 * 3600   # an unfinished round is closed after this silence
NOTE_MAX = 200


# ---------- answers typed by hand ----------

def norm(s: str) -> str:
    s = s.lower().replace("ё", "е")
    return re.sub(r"[^a-zа-я\- ]+", " ", s).strip()


def _lev1(a: str, b: str) -> bool:
    """Edit distance <= 1 (one typo)."""
    if a == b:
        return True
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) > len(b):
        a, b = b, a
    i = 0
    while i < len(a) and a[i] == b[i]:
        i += 1
    if len(a) == len(b):
        return a[i + 1:] == b[i + 1:]
    return a[i:] == b[i + 1:]


def _all_names() -> dict[str, set[str]]:
    """Every word that is someone's name or short name -> the full names it means."""
    words: dict[str, set[str]] = {}
    for pool in (content.MALE, content.FEMALE):
        for name, (_, short) in pool.items():
            for w in [norm(name), *short.split()]:
                words.setdefault(w, set()).add(name)
    return words


NAME_WORDS = _all_names()
SURNAME_WORDS = {norm(content.surname_for(s, sex)): s for s in content.SURNAMES for sex in "mf"}


def name_matches(word: str, name: str) -> bool:
    """A typed word names this person: the name, its short form, or the name with one typo."""
    if word in NAME_WORDS:                         # a real name: right only if it is this one
        return name in NAME_WORDS[word]
    target = norm(name)
    return len(target) >= 5 and _lev1(word, target)


def surname_matches(word: str, surname: str, sex: str) -> bool:
    base = next(b for b in content.SURNAMES if content.surname_for(b, sex) == surname)
    if word in SURNAME_WORDS:                      # a real surname (either gender form)
        return SURNAME_WORDS[word] == base
    return _lev1(word, norm(surname)) or _lev1(word, norm(base))


# ---------- people ----------

def full_name(p) -> str:
    return f"{p['name']} {p['surname']}" if p["surname"] else p["name"]


def hint_for(p) -> str:
    """Ready-made images for the name and the surname."""
    pool = content.MALE if p["sex"] == "m" else content.FEMALE
    lines = [f"{p['name']} → {pool[p['name']][0]}"]
    if p["surname"]:
        base = next((b for b in content.SURNAMES if content.surname_for(b, p["sex"]) == p["surname"]), None)
        if base:
            lines.append(f"{p['surname']} → {content.SURNAMES[base]}")
    return "\n".join(lines)


def pick_faces(user_id: int, n: int, sex: str) -> list[str]:
    used = db.used_faces(user_id)
    free = [f for f, s in FACES.items() if s == sex and f not in used]
    random.shuffle(free)
    if len(free) < n:       # the pool is over: the people remembered for good, then the oldest ones, give way
        old = (f for f in used if FACES.get(f) == sex)
        for face in sorted(old, key=lambda f: (-used[f][0], used[f][1])):
            db.forget_face(user_id, face)
            free.append(face)
            if len(free) >= n:
                break
    return free[:n]


def next_sex(user_id: int) -> str:
    """Who the next level round is about: men and women by turns.

    A round has people of one sex only: in a mixed one the face's sex gives the answer away (the only man of
    the round is called by the only man's name, «Где Марина?» is not any of the men)."""
    prev = db.last_level_state(user_id)
    return {"m": "f", "f": "m"}.get((prev or {}).get("sex")) or random.choice("mf")


def new_people(user_id: int, n: int, fields: tuple[str, ...], sex: str) -> list[int]:
    known = set(db.known_names(user_id, sex))
    names: set[str] = set()
    surnames = random.sample(list(content.SURNAMES), n)
    jobs = random.sample(list(content.JOBS), n)
    pool = list(content.MALE if sex == "m" else content.FEMALE)
    ids = []
    for k, face in enumerate(pick_faces(user_id, n, sex)):
        fresh = [x for x in pool if x not in names and x not in known] or [x for x in pool if x not in names]
        name = random.choice(fresh)
        names.add(name)
        ids.append(db.add_person(user_id, face, sex, name,
                                 content.surname_for(surnames[k], sex) if "surname" in fields else None,
                                 jobs[k] if "job" in fields else None))
    return ids


def grade(p, score: float, now: float) -> None:
    """Move the person along the review ladder after the first answer about them in a round."""
    box = p["box"]
    if score >= 1:
        box += 1
        if box >= len(BOX_GAP):
            db.set_person(p["id"], p["user_id"], retired=1, box=box, seen_at=now, reps=p["reps"] + 1)
            return
    elif score > 0:
        box = max(box - 1, min(box, 1))
    else:
        box = 0
    db.set_person(p["id"], p["user_id"], box=box, due_at=now + BOX_GAP[box], seen_at=now, reps=p["reps"] + 1,
                  lapses=p["lapses"] + (score < 1))


# ---------- rounds ----------

def level_of(user) -> int:
    """The level played now (after the last one it is played again and again)."""
    return min(user["level"], content.MAX_LEVEL)


def current_round(user):
    """The user's unfinished round; one left for too long is closed."""
    rnd = db.active_round(user["user_id"])
    if rnd and time.time() - rnd["updated_at"] > ROUND_TTL:
        with db.tx():
            abandon(user, rnd)
        return None
    return rnd


def start_level(user) -> int:
    user_id = user["user_id"]
    level = level_of(user)
    n, fields, mode, reverse = content.LEVELS[level - 1]
    with db.tx():
        sex = next_sex(user_id)
        people = new_people(user_id, n, fields, sex)
        lesson = level in content.LESSONS and level not in json.loads(user["lessons"])
        st = {"phase": "lesson" if lesson else "learn", "mode": mode, "reverse": reverse, "sex": sex,
              "people": people, "i": 0,
              "hint": False, "queue": [], "q": None, "marks": "", "sum": 0.0, "total": n + reverse}
        rid = db.new_round(user_id, "level", level, st)
        if not lesson:
            _meet(user_id, people[0])
        db.set_view(user_id, "round", rid)
    return rid


def start_review(user) -> int | None:
    user_id = user["user_id"]
    with db.tx():
        due = db.due_people(user_id, time.time(), REVIEW_MAX)
        if not due:
            return None
        people = [p["id"] for p in due]
        random.shuffle(people)
        st = {"phase": "quiz", "mode": "type" if user["level"] >= 4 else "choice", "reverse": 0, "people": people,
              "i": 0, "hint": False, "queue": [{"t": "name", "pid": pid, "retry": False} for pid in people],
              "q": None, "marks": "", "sum": 0.0, "total": len(people)}
        rid = db.new_round(user_id, "review", None, st)
        _advance(user, db.get_round(rid, user_id), st)
        db.save_round(rid, st)
        db.set_view(user_id, "round", rid)
    return rid


def _meet(user_id: int, pid: int) -> None:
    now = time.time()
    db.set_person(pid, user_id, met=1, box=0, due_at=now + BOX_GAP[0], seen_at=now)


def abandon(user, rnd) -> None:
    """Close an unfinished round. People the user never saw disappear; the rest wait in the reviews."""
    user_id = user["user_id"]
    st = json.loads(rnd["state"])
    if rnd["kind"] == "level":
        people = db.get_people(st["people"], user_id)
        db.delete_people([pid for pid, p in people.items() if not p["met"]], user_id)
    db.close_round(rnd["id"], "dropped", st)
    db.set_view(user_id, "menu")


def _options(right: str, near: list[str], pool: list[str], n: int) -> list[str]:
    """The right answer among n options: first the ones easy to confuse with it, then random ones."""
    opts = [right]
    random.shuffle(near)
    rest = [x for x in pool if x != right]
    random.shuffle(rest)
    for x in near + rest:
        if x not in opts:
            opts.append(x)
        if len(opts) == n:
            break
    random.shuffle(opts)
    return opts


def _prepare(user_id: int, kind: str, st: dict, q: dict) -> dict:
    people = db.get_people(st["people"], user_id)
    p = people[q["pid"]]
    q["got"] = {}
    q["said"] = []
    q["step"] = 0
    if q["t"] == "face":
        q["by"] = "job" if p["job"] and random.random() < 0.4 else "name"
        # faces of the same sex only: «Где Марина?» next to men is answered without remembering anything
        same = [pid for pid, x in people.items() if pid != p["id"] and x["sex"] == p["sex"]]
        random.shuffle(same)
        faces = [p["id"], *same[:3]]
        if len(faces) < 4:          # few people of this sex in the round: people met before fill the picture
            extra = [x["id"] for x in db.met_people(user_id, p["sex"])
                     if x["id"] not in people and x["name"] != p["name"] and not (p["job"] and x["job"] == p["job"])]
            random.shuffle(extra)
            faces += extra[:4 - len(faces)]
        random.shuffle(faces)
        q["faces"] = faces
        return q
    typed = st["mode"] == "type"
    q["steps"] = ["full" if typed and p["surname"] else "name"] + (["job"] if p["job"] else [])
    q["opts"] = {}
    if not typed:
        near = [x["name"] for x in people.values() if x["sex"] == p["sex"]]
        if kind == "review":
            near += db.known_names(user_id, p["sex"])
        q["opts"]["name"] = _options(p["name"], near, list(content.MALE if p["sex"] == "m" else content.FEMALE), 4)
    if p["job"]:
        near = [x["job"] for x in people.values() if x["job"]]
        if kind == "review":
            near += db.known_names(user_id, "", "job")
        q["opts"]["job"] = _options(p["job"], near[:12], list(content.JOBS), 6)
    return q


def _advance(user, rnd, st: dict) -> None:
    """The next question, or the end of the round."""
    if st["queue"]:
        st["q"] = _prepare(user["user_id"], rnd["kind"], st, st["queue"].pop(0))
        st["phase"] = "quiz"
    else:
        st["q"] = None
        st["phase"] = "done"


def _build_queue(st: dict) -> None:
    order = st["people"][:]
    random.shuffle(order)
    if len(order) > 1 and order[0] == st["people"][-1]:        # the last face shown is still before the eyes
        order[0], order[-1] = order[-1], order[0]
    queue = [{"t": "name", "pid": pid, "retry": False} for pid in order]
    # "which of the four is …?" goes after the direct questions: it shows faces next to a name
    for pid in random.sample(st["people"], st["reverse"]):
        queue.append({"t": "face", "pid": pid, "retry": False})
    st["queue"] = queue


def _complete(user, rnd, st: dict) -> str | None:
    """The current question is fully answered: count it, then a correction screen or the next question."""
    user_id = user["user_id"]
    q = st["q"]
    now = time.time()
    score = sum(q["got"].values()) / len(q["got"])
    db.add_answer(user_id, rnd["id"], q["pid"], q["t"], q["retry"], score, " ".join(q["said"]))
    if not q["retry"]:
        st["marks"] += "g" if score >= 1 else "r" if score <= 0 else "y"
        st["sum"] += score
        if q["t"] == "name":
            p = db.get_person(q["pid"], user_id)
            if rnd["kind"] == "level":      # a new person: remembered -> tomorrow, not remembered -> in 10 minutes
                db.set_person(p["id"], user_id, box=1 if score >= 1 else 0, seen_at=now, reps=1,
                              due_at=now + BOX_GAP[1 if score >= 1 else 0], lapses=int(score < 1))
            else:
                grade(p, score, now)
    if score < 1:
        st["phase"] = "fix"
        if not q["retry"]:                 # asked once more at the end of the round
            st["queue"].append({"t": q["t"], "pid": q["pid"], "retry": True})
        return None
    _advance(user, rnd, st)
    return "✅"


def _finish(user, rnd, st: dict) -> None:
    user_id = user["user_id"]
    share = st["sum"] / st["total"] if st["total"] else 0.0
    result = {"share": share, "marks": st["marks"], "kind": rnd["kind"], "level": rnd["level"]}
    fields = {}
    if rnd["kind"] == "level":
        level = rnd["level"]
        result["stars"] = stars = 0 if share < PASS else 1 if share < 0.9 else 2 if share < 1 else 3
        result["passed"] = stars > 0
        result["first"] = db.people_stats(user_id, FIRM_BOX)[0] <= len(st["people"])
        if stars:
            best = json.loads(user["stars"])
            if stars > best.get(str(level), 0):
                best[str(level)] = stars
                fields["stars"] = json.dumps(best)
            if user["level"] == level:
                fields["level"] = level + 1
                result["unlocked"] = level + 1
    today = datetime.now(VN_TZ).date()
    if user["streak_day"] != today.isoformat():
        yesterday = (today - timedelta(days=1)).isoformat()
        fields["streak"] = user["streak"] + 1 if user["streak_day"] == yesterday else 1
        fields["streak_day"] = today.isoformat()
    if fields:
        db.set_user(user_id, **fields)
    db.close_round(rnd["id"], "done", st, result)
    db.set_view(user_id, "result", rnd["id"])


class Stale(Exception):
    """The button belongs to a screen that is no longer current."""


def press(user, kind: str, arg: str) -> str | None:
    """A button of the round screen. Returns the text of the pop-up, if any."""
    user_id = user["user_id"]
    with db.tx():
        rnd = db.active_round(user_id)
        if not rnd:
            raise Stale
        st = json.loads(rnd["state"])
        phase = st["phase"]
        toast = None
        if kind == "go" and phase == "lesson":
            seen = json.loads(user["lessons"])
            db.set_user(user_id, lessons=json.dumps(sorted({*seen, rnd["level"]})))
            st["phase"] = "learn"
            _meet(user_id, st["people"][0])
        elif kind == "hint" and phase == "learn" and not st["hint"]:
            st["hint"] = True
        elif kind == "next" and phase == "learn":
            st["i"] += 1
            st["hint"] = False
            if st["i"] < len(st["people"]):
                _meet(user_id, st["people"][st["i"]])
            else:
                _build_queue(st)
                _advance(user, rnd, st)
        elif kind == "a" and phase == "quiz" and arg.isdigit():
            q = st["q"]
            k = int(arg)
            if q["t"] == "face":
                if k >= len(q["faces"]):
                    raise Stale
                q["got"]["face"] = q["faces"][k] == q["pid"]
                q["said"].append(str(k + 1))
                toast = _complete(user, rnd, st)
            else:
                step = q["steps"][q["step"]]
                opts = q["opts"].get(step)
                if not opts or k >= len(opts):
                    raise Stale
                p = db.get_person(q["pid"], user_id)
                q["got"][step] = opts[k] == p[step]
                q["said"].append(opts[k])
                toast = _next_step(user, rnd, st)
        elif kind == "dk" and phase == "quiz":
            q = st["q"]
            for step in q["steps"][q["step"]:] if q["t"] == "name" else ["face"]:
                for field in (("name", "surname") if step == "full" else (step,)):
                    q["got"][field] = False
            q["said"].append("—")
            toast = _complete(user, rnd, st)
        elif kind == "ok" and phase == "fix":
            _advance(user, rnd, st)
        else:
            raise Stale
        if st["phase"] == "done":
            _finish(user, rnd, st)
        else:
            db.save_round(rnd["id"], st)
            db.bump_ui(user_id)
    return toast


def _next_step(user, rnd, st: dict) -> str | None:
    q = st["q"]
    q["step"] += 1
    if q["step"] < len(q["steps"]):
        return None
    return _complete(user, rnd, st)


def typed(user, text: str) -> str | None:
    """A message sent during a round: the user's own association (while meeting a person) or a typed answer.
    Returns "note" / "answer" when the message was used, None when there is nothing to do with it."""
    user_id = user["user_id"]
    with db.tx():
        rnd = db.active_round(user_id)
        if not rnd:
            return None
        st = json.loads(rnd["state"])
        if st["phase"] == "learn":
            note = " ".join(text.split())[:NOTE_MAX]
            if not note:
                return None
            db.set_person(st["people"][st["i"]], user_id, note=note)
            db.save_round(rnd["id"], st)
            db.bump_ui(user_id)
            return "note"
        q = st["q"]
        if st["phase"] != "quiz" or q["t"] != "name" or q["steps"][q["step"]] not in ("name", "full") \
                or "name" in q["opts"]:
            return None
        words = norm(text).split()[:4]
        if not words:
            return None
        p = db.get_person(q["pid"], user_id)
        q["got"]["name"] = any(name_matches(w, p["name"]) for w in words)
        if q["steps"][q["step"]] == "full":
            q["got"]["surname"] = any(surname_matches(w, p["surname"], p["sex"]) for w in words)
        q["said"].append(" ".join(text.split())[:60])
        _next_step(user, rnd, st)
        if st["phase"] == "done":
            _finish(user, rnd, st)
        else:
            db.save_round(rnd["id"], st)
            db.bump_ui(user_id)
        return "answer"


def ago(ts: float, now: float | None = None) -> str:
    d = (now or time.time()) - ts
    if d < 3600:
        return f"{max(1, round(d / 60))} мин назад"
    if d < 86400 * 0.9:
        return f"{round(d / 3600)} ч назад"
    days = max(1, round(d / 86400))
    return "вчера" if days == 1 else f"{days} дн. назад"
