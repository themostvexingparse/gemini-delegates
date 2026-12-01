"""A stand-in for the `agy` CLI, used by smoke_test.py. It speaks the same stream-json protocol agyfleet parses.

FAKE_AGY_MODE=ok    write hello.txt in the workspace and finish with STATUS: COMPLETE (default)
FAKE_AGY_MODE=hang  start, then go silent forever (exercises the stall watchdog and `kill`)
"""
import json
import os
import sys
import time
import uuid


def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def step(i, typ, state, **kw):
    emit({"event": "step_update", "step_update": {"step_index": i, "step_type": typ, "state": state, **kw}})


prompt = sys.stdin.read()
emit({"event": "init", "conversation_id": str(uuid.uuid4()),
      "init": {"cwd": os.getcwd(), "model": "fake", "permission_mode": "default"}})
step(0, "user_input", "DONE")
if os.environ.get("FAKE_AGY_MODE") == "hang":
    while True:
        time.sleep(60)
path = os.path.join(os.getcwd(), "hello.txt")
params = {"TargetFile": path}
step(1, "tool", "ACTIVE", tool_name="write_file", tool_info={"parameters": params})
with open(path, "w", encoding="utf-8") as f:
    f.write("hello from a fake delegate\n")
step(1, "tool", "DONE", tool_name="write_file", tool_info={"parameters": params}, duration_seconds=0.1)
step(2, "agent_response", "DONE", usage={"output_tokens": 42, "thinking_tokens": 7})
emit({"event": "result", "result": {
    "status": "SUCCESS", "denied_actions": [],
    "response": "SUMMARY\nWrote hello.txt.\n\nFILES CHANGED\n- hello.txt\n\nVERIFICATION\n- none\n\n"
                "OPEN ISSUES\n- none\n\nSTATUS: COMPLETE"}})
