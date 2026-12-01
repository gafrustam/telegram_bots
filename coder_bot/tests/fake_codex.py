#!/home/ubuntu/coder_bot/.venv/bin/python
"""Stands in for `codex exec --json` in tests, and for `codex app-server` when the bot asks about the quota.

The prompt says what to do. CODEX_QUOTA: the 5-hour limit (back in 2 hours). CODEX_WEEKLY: the weekly limit (back in
4 days). CODEX_FAIL: an error. CODEX_SLOW n: works n seconds. CODEX_LGTM: a review without remarks.
LEAD_OUT_AFTER_REVIEW / LEAD_GONE_AFTER_REVIEW: the review mentions LIMIT / WEEKLY (the fake Claude stops at it).
The answer follows the step: a task of its own, a takeover, a self-check; otherwise a review with a remark.
What app-server reports is in the file FAKE_LOG.window: five_hour (the default), weekly, or free."""
import json, os, re, sys, time, uuid
from pathlib import Path

args = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps(["codex", *args]) + "\n")
window = Path(os.environ["FAKE_LOG"] + ".window")


def emit(**row):
    print(json.dumps(row, ensure_ascii=False), flush=True)


if args and args[0] == "app-server":
    kind = window.read_text() if window.exists() else "five_hour"
    windows = {
        "five_hour": {"primary": {"usedPercent": 100, "resetsAt": int(time.time()) + 7200, "windowDurationMins": 300}},
        "weekly": {"primary": {"usedPercent": 40, "resetsAt": int(time.time()) + 7200, "windowDurationMins": 300},
                   "secondary": {"usedPercent": 100, "resetsAt": int(time.time()) + 4 * 86400, "windowDurationMins": 10080}},
        "free": {"primary": {"usedPercent": 10, "resetsAt": int(time.time()) + 7200, "windowDurationMins": 300}},
    }[kind]
    for line in sys.stdin:
        req = json.loads(line)
        emit(id=req["id"], result={"rateLimits": windows})
    sys.exit()
prompt = sys.stdin.read()
with open(os.environ["FAKE_LOG"] + ".prompts", "a") as f:
    f.write(json.dumps(prompt, ensure_ascii=False) + "\n")
thread = args[args.index("resume") + 1] if "resume" in args else "codex-" + uuid.uuid4().hex[:8]
emit(type="thread.started", thread_id=thread)
slow = re.search(r"CODEX_SLOW (\d+(?:\.\d+)?)", prompt)
if slow:
    time.sleep(float(slow[1]))
for mark, kind in (("CODEX_WEEKLY", "weekly"), ("CODEX_QUOTA", "five_hour")):
    if mark in prompt:
        window.write_text(kind)
        emit(type="turn.failed", error={"message": "You've hit your usage limit. Try again in 2 hours."})
        sys.exit(1)
if "CODEX_FAIL" in prompt:
    emit(type="turn.failed", error={"message": "boom"})
    sys.exit(1)
if "Эту задачу начал" in prompt:
    text = "доделал за напарника"
elif "задачу целиком делаешь ты" in prompt:
    text = "сделано без напарника"
elif "итог за тобой" in prompt:
    text = "итог от codex"
elif "Ревью не будет" in prompt:
    text = "итог от codex после самопроверки"
elif "CODEX_LGTM" in prompt:
    text = "всё проверил\n[[LGTM]]"
else:
    text = ("LIMIT " if "LEAD_OUT_AFTER_REVIEW" in prompt else "WEEKLY " if "LEAD_GONE_AFTER_REVIEW" in prompt else "")
    text += "поправь строку 3\n[[CHANGES]]"
emit(type="item.completed", item={"type": "command_execution", "command": "pytest -q"})
emit(type="item.completed", item={"type": "agent_message", "text": text})
emit(type="turn.completed")
