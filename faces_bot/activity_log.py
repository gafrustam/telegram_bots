"""Human-readable activity journal for the owner: who played which round and how it ended, errors.

One file per day in logs/ (dir 700, files 600), Vietnam time, kept 90 days.
Separate from the technical log (journalctl -u faces-bot).
"""

import os
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

LOG_DIR = Path(__file__).resolve().parent / "logs"
VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")
KEEP_DAYS = 90


def event(text: str) -> None:
    """One-line event: · 19:41:02 text."""
    try:
        LOG_DIR.mkdir(mode=0o700, exist_ok=True)
        path = LOG_DIR / f"{datetime.now(VN_TZ):%Y-%m-%d}.log"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(f"· {datetime.now(VN_TZ):%H:%M:%S} {text}\n")
    except OSError:
        pass


def cleanup() -> None:
    cutoff = time.time() - timedelta(days=KEEP_DAYS).total_seconds()
    for path in LOG_DIR.glob("*.log"):
        if path.stat().st_mtime < cutoff:
            path.unlink(missing_ok=True)
