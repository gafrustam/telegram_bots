"""Spaced repetition logic: FSRS-6 scheduling, study-day boundaries, formatting, input parsing.

FSRS (the algorithm modern Anki uses) models every card with two numbers:
  stability S — days until recall probability drops to 90%,
  difficulty D — 1..10, how hard the card is for this user.
Recall probability (retrievability) decays along a power-law forgetting curve R(t, S).
A card is scheduled for the moment R falls to the deck's desired retention.

One word is one card with one forgetting curve. Its other direction (translation → word) is not a card of its
own but the harder way to review the same word: while the memory is young the word is recognised
(word → translation); once it holds for PROD_STABILITY days, its reviews ask for the word itself.
Producing a word is harder than recognising it — on the same curve it is like recognising it after PROD_TIME
times as long — so FSRS sees such a review at a lower recall probability, and a success strengthens the
memory more. A word forgotten this way relearns the direction it failed, is recognised again for a while and
climbs back to the harder reviews.
"""

import random
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from itertools import takewhile
from zoneinfo import ZoneInfo

from fsrs import Card, Rating, Scheduler, State
from fsrs.scheduler import DEFAULT_PARAMETERS

TZ = ZoneInfo("Asia/Ho_Chi_Minh")
ROLLOVER_HOUR = 4  # a study day starts at 04:00, like in Anki: a late-night session counts as "today"
LEARNING_STEPS = (timedelta(minutes=1), timedelta(minutes=10))
RELEARNING_STEPS = (timedelta(minutes=10),)
LEARN_AHEAD = timedelta(minutes=20)  # when nothing else is left, learning cards may be shown this early
MATURE_DAYS = 21  # Anki's threshold between a "young" and a "mature" card
LEECH_LAPSES = 8
PROD_STABILITY = 4.0  # days: a word that holds this long is reviewed the hard way, translation → word
PROD_TIME = 2.0  # producing a word ≈ recognising it after twice the time, on the same forgetting curve

RATING_LABEL = {  # Anki's Again / Hard / Good / Easy
    Rating.Again: "🔴 Не вспомнил",
    Rating.Hard: "🟠 С трудом",
    Rating.Good: "🟢 Вспомнил",
    Rating.Easy: "🔵 Легко",
}
RATING_DOT = {1: "🔴", 2: "🟠", 3: "🟢", 4: "🔵"}

_schedulers: dict[tuple, Scheduler] = {}


def scheduler(retention: float, params=None) -> Scheduler:
    """FSRS scheduler for a desired retention; `params` — the user's own fitted parameters, if any."""
    key = (round(retention, 2), tuple(params) if params else None)
    if key not in _schedulers:
        try:
            parameters = tuple(params) if params else DEFAULT_PARAMETERS
            _schedulers[key] = Scheduler(parameters=parameters, desired_retention=key[0],
                                         learning_steps=LEARNING_STEPS, relearning_steps=RELEARNING_STEPS)
        except ValueError:  # parameters py-fsrs won't take: never block reviews, use the default ones
            return scheduler(retention)
    return _schedulers[key]


_base = scheduler(0.9)
DECAY = _base._DECAY
FACTOR = _base._FACTOR


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


# ---------- study days ----------

def day_of(dt: datetime):
    """Study-day date of a moment (the day rolls over at ROLLOVER_HOUR local time)."""
    return (dt.astimezone(TZ) - timedelta(hours=ROLLOVER_HOUR)).date()


def day_start(now: datetime) -> datetime:
    local = now.astimezone(TZ)
    start = local.replace(hour=ROLLOVER_HOUR, minute=0, second=0, microsecond=0)
    if local.hour < ROLLOVER_HOUR:
        start -= timedelta(days=1)
    return start.astimezone(timezone.utc)


def day_end(now: datetime) -> datetime:
    return day_start(now) + timedelta(days=1)


# ---------- memory model ----------

def production(row) -> bool:
    """Is the next review of this card the harder one, translation → word?"""
    if not row.get("deck_reverse"):
        return False
    if row["state"] == State.Review:
        return (row["stability"] or 0) >= PROD_STABILITY
    # a relearning step re-tests the direction that was just forgotten; new words are recognised first
    return row["state"] == State.Relearning and bool(row.get("prod"))


def retrievability(stability: float | None, last_review: datetime | None, at: datetime, prod: bool = False,
                   params=None) -> float | None:
    """Probability of recalling the card at `at` (continuous time, for display); for the harder production
    review the time counts PROD_TIME times."""
    if not stability or not last_review:
        return None
    days = max(0.0, (at - last_review).total_seconds() / 86400) * (PROD_TIME if prod else 1)
    decay = -params[20] if params else DECAY
    factor = 0.9 ** (1 / decay) - 1
    return (1 + factor * days / stability) ** decay


def days_until(stability: float, target: float) -> float:
    """Days after a review until R falls to `target`."""
    return stability / FACTOR * (target ** (1 / DECAY) - 1)


def to_fsrs(row, now: datetime, prod: bool = False) -> Card:
    """Build an FSRS card. last_review is shifted so that elapsed days equal the number of study days
    passed (like Anki): a card answered yesterday evening and reviewed this morning counts as 1 day,
    not as a same-day repeat. For a production review the elapsed time is stretched by PROD_TIME."""
    last = row["last_review"]
    if last is not None:
        days = (day_of(now) - day_of(last)).days
        last = now - timedelta(days=round(days * PROD_TIME) if prod else days)
    return Card(
        card_id=row["id"],
        state=State(row["state"]),
        step=row["step"],
        stability=row["stability"],
        difficulty=row["difficulty"],
        due=row["due"],
        last_review=last,
    )


@dataclass
class Outcome:
    state: int
    step: int | None
    stability: float
    difficulty: float
    due: datetime
    interval: timedelta


def preview(row, retention: float, now: datetime) -> dict[int, Outcome]:
    """What each of the four buttons would do to the card."""
    sch = scheduler(retention, row.get("params"))
    card = to_fsrs(row, now, production(row))
    result = {}
    for rating in Rating:
        # FSRS adds random "fuzz" to intervals (so cards added together don't stay together forever).
        # Seeding per card makes the interval on the button the same as the one applied; one seed for all
        # four buttons moves them together, so the fuzz can't put "Hard" after "Good"
        random.seed(f"{row['id']}:{row['reps']}")
        new, _ = sch.review_card(card, rating, review_datetime=now)
        result[int(rating)] = Outcome(int(new.state), new.step, new.stability, new.difficulty, new.due, new.due - now)
    # like Anki: a better answer always brings the card back later ("Good" and "Easy" never both say 1 day)
    for worse, better in ((2, 3), (3, 4)):
        a, b = result[worse], result[better]
        if a.state == b.state == State.Review and b.interval.days <= a.interval.days:
            b.due = now + timedelta(days=min(a.interval.days + 1, sch.maximum_interval))
            b.interval = b.due - now
    return result


def status(row) -> tuple[str, str]:
    """(emoji, name) of a card's learning status."""
    if row["suspended"]:
        return "⏸", "Приостановлена"
    if row["reps"] == 0:
        return "🆕", "Новая"
    if row["state"] == State.Learning:
        return "🌱", "Изучается"
    if row["state"] == State.Relearning:
        return "🔄", "Переучивается"
    if (row["stability"] or 0) >= MATURE_DAYS:
        return "🌳", "Выучена"
    return "🌿", "Молодая"


# ---------- personal parameters ----------

def training_items(rows) -> list[list[tuple[int, int]]]:
    """Review history (rows of card_id, rating, reviewed_at, prod, was_new, ordered by card and time) → FSRS
    training items [(rating, days since the previous answer), ...], one per answer given a day or more after
    the previous one. A card's history restarts at its last first-time answer ("learn again" resets it);
    production answers count with the stretched time, the same way they are scheduled."""
    by_card: dict[int, list] = {}
    for r in rows:
        by_card.setdefault(r["card_id"], []).append(r)
    items = []
    for revs in by_card.values():
        starts = [i for i, r in enumerate(revs) if r["was_new"]]
        if not starts:
            continue
        hist, prev = [], None
        for r in revs[starts[-1]:]:
            day = day_of(r["reviewed_at"])
            dt = 0 if prev is None else (day - prev).days
            if r["prod"]:
                dt = round(dt * PROD_TIME)
            hist.append((int(r["rating"]), dt))
            prev = day
            if dt > 0:
                items.append(list(hist))
    return items


def fit(items, current=None) -> tuple[list[float], float, float]:
    """Fit FSRS parameters to the user's answers: (parameters, log loss now, log loss with them)."""
    from fsrs_rs_python import FSRS, FSRSItem, FSRSReview  # the Rust optimizer, only needed here

    data = [FSRSItem([FSRSReview(r, t) for r, t in h]) for h in items]
    base = list(current or DEFAULT_PARAMETERS)
    new = [float(x) for x in FSRS(base).compute_parameters(data, num_relearning_steps=len(RELEARNING_STEPS))]
    Scheduler(parameters=new)  # raises if py-fsrs would not accept them
    return new, FSRS(base).evaluate(data).log_loss, FSRS(new).evaluate(data).log_loss


# ---------- formatting ----------

def _num(x: float) -> str:
    s = f"{x:.1f}".replace(".", ",")
    return s[:-2] if s.endswith(",0") else s


def fmt_interval(td: timedelta) -> str:
    sec = max(0, td.total_seconds())
    if sec < 3600:
        return f"{max(1, round(sec / 60))} мин"
    if sec < 86400:
        return f"{round(sec / 3600)} ч"
    days = sec / 86400
    if days < 31:
        return f"{round(days)} д"
    if days < 365:
        return f"{_num(days / 30.4)} мес"
    return f"{_num(days / 365)} г"


def fmt_days(days: float) -> str:
    return fmt_interval(timedelta(days=days))


def fmt_pct(r: float | None) -> str:
    return "—" if r is None else f"{round(r * 100)}%"


def fmt_dt(dt: datetime) -> str:
    return dt.astimezone(TZ).strftime("%d.%m.%Y %H:%M")


def fmt_when(due: datetime, now: datetime) -> str:
    """Human 'when' for a due date: сейчас / через 5 мин / сегодня / завтра / через 12 д."""
    if due <= now:
        return "сейчас"
    if due - now < timedelta(hours=1):
        return "через " + fmt_interval(due - now)
    days = (day_of(due) - day_of(now)).days
    if days <= 0:
        return "сегодня"
    if days == 1:
        return "завтра"
    return "через " + fmt_days(days)


def bar(done: int, total: int, width: int = 10) -> str:
    filled = 0 if total <= 0 else round(width * done / total)
    return "▰" * filled + "▱" * (width - filled)


def fmt_duration(seconds: float) -> str:
    s = int(seconds)
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h} ч {m:02d} мин"
    if m:
        return f"{m} мин {s:02d} с"
    return f"{s} с"


# ---------- voice ----------

CYRILLIC = re.compile(r"[А-Яа-яЁё]")
EXAMPLE_MARK = re.compile(r"\*(\S(?:[^*\n]*\S)?)\*")  # *form* in an example: what the example is there to show
MAX_SPEECH = 1000


def spoken_example(line: str) -> str:
    """The part of an example line in the language being learned: 'Eu *sou* daqui. — Я местный. · ...' ->
    'Eu sou daqui.'; a dialogue keeps all its replies: '— Quer? — Não! — Хочешь? — Нет!' -> 'Quer? Não!'."""
    parts = [p.strip(" —") for p in line.replace("*", "").split(" · ")[0].split(" — ")]
    if not any(CYRILLIC.search(p) for p in parts):
        return parts[0]  # no Russian translation: whatever follows the dash isn't known to be the same language
    return " ".join(takewhile(lambda p: not CYRILLIC.search(p), parts))


def speech_text(front: str, extra: str = "") -> str:
    """What 🔊 says: the word without remarks, then its examples, each without the translation
    ('bom / boa', 'O filme é *bom*. — Фильм хороший.\nA casa é *boa*. — Дом хороший.' ->
    'bom, boa. O filme é bom. A casa é boa.')."""
    word = re.sub(r"\s*/\s*", ", ", re.sub(r"\([^)]*\)", " ", front or ""))
    word = " ".join(word.split()).strip(" ,;.")
    if CYRILLIC.search(word):
        return ""  # the front side is not the language being learned
    said = [word] + [spoken_example(line) for line in (extra or "").splitlines()]
    return " ".join(x if x[-1] in ".!?…" else x + "." for x in said if x)[:MAX_SPEECH]


# ---------- parsing cards from text ----------

# Tried in order; the first separator found in a line splits it into front and back.
SEPARATORS = [
    re.compile(r"\t"),
    re.compile(r"\s*\|\s*"),
    re.compile(r"\s*[—–]\s*"),
    re.compile(r"\s+-\s+"),
    re.compile(r"\s*;\s*"),
    re.compile(r"\s+=\s+"),
]
MAX_SIDE = 1000


def split_line(line: str) -> tuple[str, str, str] | None:
    """'front — back' or 'front — back — example' -> (front, back, extra)."""
    line = line.strip()
    for sep in SEPARATORS:
        parts = [p.strip() for p in sep.split(line, maxsplit=2)]
        if len(parts) >= 2 and parts[0] and parts[1]:
            extra = parts[2] if len(parts) == 3 else ""
            return parts[0][:MAX_SIDE], parts[1][:MAX_SIDE], extra[:MAX_SIDE]
    return None


def parse_cards(text: str) -> tuple[list[tuple[str, str, str]], list[str]]:
    """Split text into (front, back, extra) cards, one per line. Returns (cards, lines that could not be parsed)."""
    pairs, bad = [], []
    for line in text.splitlines():
        line = line.strip().strip("﻿")
        if not line:
            continue
        pair = split_line(line)
        if pair:
            pairs.append(pair)
        else:
            bad.append(line)
    return pairs, bad


# ---------- typed answers ----------

def _norm(s: str) -> str:
    s = s.lower().replace("ё", "е")
    s = re.sub(r"\([^)]*\)", " ", s)  # "(informal)" and similar remarks don't have to be typed
    s = re.sub(r"[^\w\s]", " ", s)
    return " ".join(s.split())


def _fold(s: str) -> str:
    """Latin letters without diacritics: 'você' -> 'voce' (Cyrillic й and ё are left alone)."""
    return "".join(
        "".join(c for c in unicodedata.normalize("NFKD", ch) if not unicodedata.combining(c))
        if "LATIN" in unicodedata.name(ch, "") else ch
        for ch in s)


def check_answer(typed: str, back: str) -> tuple[str, float]:
    """('exact'|'close'|'wrong', similarity). Any of the comma/slash separated variants counts."""
    variants = {back} | {v for v in re.split(r"[,;/\n]", back) if v.strip()}
    t = _norm(typed)
    best = 0.0
    for v in variants:
        nv = _norm(v)
        if not nv:
            continue
        if t == nv:
            ratio = 1.0
        elif _fold(t) == _fold(nv):
            ratio = 0.95  # only the accents differ ("voce" for "você"): almost, not wrong
        else:
            ratio = SequenceMatcher(None, t, nv).ratio()
        best = max(best, ratio)
    if best >= 0.999:
        return "exact", best
    if best >= 0.8:
        return "close", best
    return "wrong", best
