"""Human-readable activity journal: the owner's messages, Claude's answers, commands and changed files.

One file per day in logs/ (dir 700, files 600), times in Vietnam time. Secrets are replaced with
asterisks before anything is written. Separate from the technical log (journalctl -u coder-bot).
"""

import os
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

LOG_DIR = Path(__file__).resolve().parent / "logs"
VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")
KEEP_DAYS = 90
STARS = "********"

# Well-known key formats
SECRET_RE = re.compile(
    r"sk-[A-Za-z0-9_\-]{20,}"                 # OpenAI / Anthropic
    r"|gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,}"
    r"|xox[abposr]-[A-Za-z0-9\-]{10,}"         # Slack
    r"|AKIA[0-9A-Z]{16}"                       # AWS access key id
    r"|AIza[0-9A-Za-z_\-]{35}"                 # Google
    r"|\b\d{8,10}:[A-Za-z0-9_\-]{35}\b"         # Telegram bot token
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)"
)
# NAME=value / NAME: value where the name looks like a secret: keep the name, hide the value
ASSIGNMENT_RE = re.compile(
    r"(?i)\b([A-Z0-9_\-]*(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|PWD|CREDENTIALS?|AUTH)[A-Z0-9_\-]*)"
    r"(\s*[=:]\s*)(['\"]?)(?!bearer\b)([^\s'\"]{4,})\3"
)
BEARER_RE = re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-~+/=]{8,}")
# A token-like word: long, no spaces, mixes letters and digits (used for secrets of unknown format)
TOKEN_WORD_RE = re.compile(r"(?=[^\s]*\d)(?=[^\s]*[A-Za-z])[A-Za-z0-9_\-+/=.:]{12,}")


def find_secrets(text: str) -> list[str]:
    return SECRET_RE.findall(text or "")


def token_words(text: str) -> list[str]:
    """Token-like words of a message that Claude flagged as containing a secret."""
    return [w for w in TOKEN_WORD_RE.findall(text or "") if "/" not in w[:2] and not w.startswith("http")]


def redact(text: str, extra: list[str] = (), aggressive: bool = True) -> str:
    """Replace secrets with asterisks. `extra`: exact strings known to be secret.
    `aggressive` also hides values of NAME=value pairs and bearer tokens (may over-redact code)."""
    if not text:
        return text
    for secret in sorted(set(extra), key=len, reverse=True):
        text = text.replace(secret, STARS)
    text = SECRET_RE.sub(STARS, text)
    if not aggressive:
        return text
    text = BEARER_RE.sub(lambda m: m[1] + STARS, text)  # before ASSIGNMENT_RE, which would eat "Bearer"
    return ASSIGNMENT_RE.sub(
        lambda m: m[0] if m[4] == STARS else f"{m[1]}{m[2]}{m[3]}{STARS}{m[3]}", text
    )


# ---------- changed files ----------

SKIP_DIRS = {".cache", ".npm", ".nvm", "node_modules", ".venv", ".venvs", "venv", "__pycache__", ".git",
             ".claude", ".codex", "snap", ".local", "logs", "outbox", "uploads"}
SKIP_FILES = {".claude.json", ".state.json", ".state.tmp", ".viminfo", ".bash_history", ".lesshst"}


def changed_files(roots: list[str], since: float, limit: int = 200) -> list[str]:
    """Files under `roots` modified at or after `since` (catches changes made by shell commands too)."""
    found = []
    for root in roots:
        for d, dirs, files in os.walk(root, onerror=lambda e: None):
            dirs[:] = sorted(x for x in dirs if x not in SKIP_DIRS)
            for f in sorted(files):
                if f in SKIP_FILES:
                    continue
                path = os.path.join(d, f)
                try:
                    if os.lstat(path).st_mtime >= since:
                        found.append(path)
                except OSError:
                    continue
                if len(found) >= limit:
                    return found
    return found


# ---------- writing ----------

def _indent(text: str) -> str:
    return "\n".join("  " + line for line in (text or "").splitlines()) or "  (пусто)"


def write(lines: list[str]) -> None:
    """Append a block to today's journal."""
    LOG_DIR.mkdir(mode=0o700, exist_ok=True)
    path = LOG_DIR / f"{datetime.now(VN_TZ):%Y-%m-%d}.log"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n\n")


def event(text: str) -> None:
    """One-line event: a button press, a command, an error."""
    write([f"· {datetime.now(VN_TZ):%H:%M:%S} {redact(text)}"])


def task(*, task_id: str, model: str, session: str | None, new_session: bool, user_text: str,
         attachments: list[str], commands: list[str], edits: list[tuple[str, str]], other_tools: dict,
         changed: list[str], ok: bool, status: str, answer: str, duration: str, sent_files: list[str],
         secret_extra: list[str], secret_deleted: bool) -> None:
    """A whole task: what was asked, what Claude did, what it answered."""
    r = lambda s: redact(s, secret_extra)  # noqa: E731
    head = f"━━━━ {datetime.now(VN_TZ):%d.%m.%Y %H:%M:%S} · задача {task_id} · {model} · "
    head += "новая сессия" if new_session else f"сессия {(session or '?')[:8]}"
    lines = [head, "👤 Сообщение:", _indent(r(user_text))]
    if attachments:
        lines += ["📎 Вложения:", _indent("\n".join(attachments))]
    if commands:
        lines += ["⚙️ Команды:", _indent("\n".join("$ " + r(c).replace("\n", "\n  ") for c in commands))]
    edited = {p for p, _ in edits}
    if edits or changed:
        listing = [f"{p} ({tool})" for p, tool in dict.fromkeys(edits)]
        listing += [f"{p} (изменён командой)" for p in changed if p not in edited]
        lines += ["✏️ Изменённые файлы:", _indent("\n".join(listing))]
    if other_tools:
        lines.append("🔧 Прочие инструменты: " + ", ".join(f"{k}×{v}" for k, v in sorted(other_tools.items())))
    lines += [f"🤖 Ответ · {status} · {duration}:", _indent(r(answer))]
    if sent_files:
        lines += ["📤 Отправлены файлы:", _indent("\n".join(sent_files))]
    if secret_deleted:
        lines.append("🔐 Сообщение с секретом удалено из чата")
    write(lines)


def cleanup() -> None:
    """Delete journal files older than KEEP_DAYS."""
    cutoff = time.time() - timedelta(days=KEEP_DAYS).total_seconds()
    for path in LOG_DIR.glob("*.log"):
        if path.stat().st_mtime < cutoff:
            path.unlink(missing_ok=True)
