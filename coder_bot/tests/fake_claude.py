#!/home/ubuntu/coder_bot/.venv/bin/python
"""Stands in for `claude -p` in tests: the same stream-json protocol, and it does what the prompt says.

SLOW n: a tool works for n seconds, messages sent meanwhile join the turn. BG n: a background task for n seconds.
DEAF: ignores the interrupt. MARK path: leaves a file. NOREPLAY: never reports taking a message. LIMIT: a usage limit
(5-hour, back in an hour). WEEKLY: the weekly limit, back in 3 days. CRASH: dies.
"""
import json, os, queue, re, sys, threading, time, uuid

args = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps(args) + "\n")
fork = "--fork-session" in args
resume = args[args.index("--resume") + 1] if "--resume" in args else None
session = (resume if not fork else None) or uuid.uuid4().hex
inbox: queue.Queue = queue.Queue()
interrupted = threading.Event()
eof = threading.Event()
deaf = False


def emit(**event):
    print(json.dumps({"session_id": session, **event}, ensure_ascii=False), flush=True)


def reader():
    for line in sys.stdin:
        event = json.loads(line)
        if event["type"] == "control_request":
            emit(type="control_response", response={"subtype": "success", "request_id": event["request_id"], "response": {"still_queued": []}})
            if not deaf:
                interrupted.set()
        else:
            inbox.put(event["message"]["content"])
    eof.set()
    inbox.put(None)


def take(text):
    if "NOREPLAY" not in first:
        emit(type="user", isReplay=True, message={"role": "user", "content": text})


def answer(text, **kw):
    emit(type="assistant", message={"content": [{"type": "text", "text": text}]})
    emit(type="result", subtype=kw.pop("subtype", "success"), is_error=kw.pop("is_error", False), result=text, **kw)


def limited(text):
    for mark, kind, hours, words in (("WEEKLY", "seven_day", 72, "You've hit your weekly limit · resets 7am (UTC)"),
                                     ("LIMIT", "five_hour", 1, "You've hit your limit")):
        if re.search(rf"(?<![A-Z_]){mark}", text):   # CODEX_WEEKLY is the fake Codex's
            emit(type="rate_limit_event", rate_limit_info={"status": "rejected", "rateLimitType": kind,
                                                           "resetsAt": int(time.time()) + hours * 3600})
            answer(words, subtype="success", is_error=True)
            return True
    return False


threading.Thread(target=reader, daemon=True).start()
first = None
background_until = 0.0
while True:
    try:
        text = inbox.get(timeout=0.05)
    except queue.Empty:
        if background_until and time.time() >= background_until:
            background_until = 0.0
            emit(type="system", subtype="task_notification", status="completed")
            emit(type="system", subtype="background_tasks_changed", tasks=[])
            emit(type="system", subtype="init")
            answer("фоновая задача закончилась")
            if eof.is_set():
                break
        continue
    if text is None:
        if background_until:
            time.sleep(max(0, background_until - time.time()))
            continue
        break
    first = first or text
    deaf = "DEAF" in first
    emit(type="system", subtype="init")
    time.sleep(0.2)                    # like the real one, it needs a moment to start a turn
    take(text)
    if "MARK " in text:
        open(text.split("MARK ")[1].split()[0], "w").write("x")
    if "CRASH" in text:
        sys.exit(3)
    if limited(text):
        continue
    if "BG " in text:
        emit(type="system", subtype="background_tasks_changed", tasks=[{"task_id": "b1"}])
        background_until = time.time() + float(text.split("BG ")[1].split()[0])
        answer("запустил в фоне")
        continue
    joined = [text]
    if "SLOW " in text:
        seconds = float(text.split("SLOW ")[1].split()[0])
        emit(type="assistant", message={"content": [{"type": "tool_use", "name": "Bash", "input": {"command": f"sleep {seconds}"}}]})
        end = time.time() + seconds
        while time.time() < end and not interrupted.is_set():
            time.sleep(0.02)
        if interrupted.is_set():
            interrupted.clear()
            emit(type="result", subtype="error_during_execution", is_error=True)
            continue
        while not inbox.empty():
            more = inbox.get()
            if more is None:
                inbox.put(None)
                break
            take(more)
            joined.append(more)
    if limited(" ".join(joined)):
        continue
    answer("ответ на: " + " + ".join(joined))
time.sleep(0.3)                        # the real one also takes a moment to exit
sys.exit(0)
