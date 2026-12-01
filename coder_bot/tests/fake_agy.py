#!/home/ubuntu/coder_bot/.venv/bin/python
"""Stands in for agy in tests: answers after the number of seconds named in the prompt."""
import json, os, re, sys, time
prompt = next(a for a in sys.argv if a.startswith("--print="))
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\n")
wait = re.search(r"SLOW (\d+(?:\.\d+)?)", prompt)
time.sleep(float(wait[1]) if wait else 0)
print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "агент ответил", "conversation_id": "agy1"}}), flush=True)
