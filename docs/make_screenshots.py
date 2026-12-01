"""Render the README screenshots: the real agyconsole, driven headless over a sample fleet.

    pip install textual
    python docs/make_screenshots.py          # writes docs/img/*.svg

The sample fleet (five agents and one message board, in a temp dir) is replayed into the console event by event, the
same way agyfleet writes it during a real run, so every view is exactly what the console renders.
"""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import agyconsole  # noqa: E402

OUT = HERE / "img"
REPO_LABEL = "~/code/payments-service"
REAL_NOW = time.time()
T0 = REAL_NOW - 30 * 60          # set in main() so the replay ends just before "now"
clock = SimpleNamespace(now=T0)
agyconsole.time = SimpleNamespace(time=lambda: clock.now, strftime=time.strftime, localtime=time.localtime)


# ----------------------------------------------------------------------------- sample fleet
AGENTS = {
    "ledger-api": dict(model="gemini-4-pro-high", start=0,
                       task="Make refunds idempotent in the ledger API",
                       body="Make `POST /v1/refunds` idempotent. Own `src/ledger/refunds.py`, `src/ledger/idempotency.py`.\n"
                            "Do not touch tests/ (ledger-tests owns them). Post exact signatures on board `refunds` first.\n\n"
                            "Done = a replayed request with the same `Idempotency-Key` returns the original refund, "
                            "never a second ledger entry."),
    "ledger-tests": dict(model="gemini-3.8-flash-high", start=20,
                         task="Write tests for idempotent refunds",
                         body="Write `tests/ledger/test_refund_idempotency.py` against the signatures ledger-api posts "
                              "on board `refunds`. Cover replay, concurrent replay, key reuse with a different body (409)."),
    "docs-sync": dict(model="gemini-3.8-flash-low", start=40,
                      task="Update the refunds API reference",
                      body="Document the `Idempotency-Key` header in `docs/api/refunds.md`."),
    "perf-audit": dict(model="gemini-4-pro-high", start=60,
                       task="Profile the settlement batch job",
                       body="Find why `settle_batch` got 3x slower since v2.14. Report only; change nothing."),
    "flaky-ci": dict(model="gemini-3.8-flash-medium", start=90,
                     task="Find the flaky test in tests/webhooks",
                     body="`test_webhook_retry_backoff` fails ~1 in 20 CI runs. Find the cause."),
}
BOARD = "refunds"


def step(idx, typ, state, **kw):
    su = {"step_index": idx, "step_type": typ, "state": state}
    su.update(kw)
    return {"step_update": su}


class Script:
    """builds one agent's NDJSON timeline: (seconds after T0, json line)"""

    def __init__(self, aid):
        self.aid, self.t, self.i, self.lines = aid, AGENTS[aid]["start"], 0, []

    def emit(self, dt, obj):
        self.t += dt
        self.lines.append((self.t, json.dumps(obj)))

    def user(self):
        self.emit(1, step(self.i, "user_input", "DONE")); self.i += 1

    def think(self, out, thought, dt=6):
        self.emit(dt, step(self.i, "agent_response", "DONE", duration_seconds=dt,
                           usage={"output_tokens": out, "thinking_tokens": thought})); self.i += 1

    def tool(self, name, params, dur=1.2, error=None, gap=7, done=True):
        self.emit(gap, step(self.i, "tool", "ACTIVE", tool_name=name, tool_info={"parameters": params}))
        if done:
            info = {"parameters": params}
            if error:
                info["error"] = {"message": error}
            self.emit(dur, step(self.i, "tool", "ERROR" if error else "DONE", tool_name=name,
                                tool_info=info, duration_seconds=dur))
        self.i += 1

    def plan(self, steps):
        self.tool("update_steps", {"steps": [{"title": t, "status": s} for t, s in steps]}, dur=0.2)

    def result(self, status, response, denied=None):
        self.emit(2, {"event": "result", "result": {"status": status, "response": response,
                                                    "denied_actions": denied or []}})


def ledger_api():
    s = Script("ledger-api"); s.user(); s.think(410, 1820)
    s.plan([("Read flow", "in_progress"), ("Post signatures", "pending"),
            ("Idempotency store", "pending"), ("Wire create_refund", "pending"), ("Self-check", "pending")])
    s.tool("list_dir", {"DirectoryPath": "src/ledger"}, 0.3)
    s.tool("view_file", {"AbsolutePath": "src/ledger/refunds.py"}, 0.4)
    s.tool("grep_search", {"Query": "create_refund(", "SearchPath": "src"}, 0.9)
    s.tool("view_file", {"AbsolutePath": "src/ledger/models.py"}, 0.3)
    s.tool("view_file", {"AbsolutePath": "src/db/migrations/0042_refunds.sql"}, 0.3)
    s.think(980, 4210, 14)
    s.plan([("Read flow", "completed"), ("Post signatures", "in_progress"),
            ("Idempotency store", "pending"), ("Wire create_refund", "pending"), ("Self-check", "pending")])
    s.tool("write_file", {"TargetFile": ".git/agy-fleet/boards/refunds/msgs/1201-ledger-api-signatures.md"}, 0.2)
    s.plan([("Read flow", "completed"), ("Post signatures", "completed"),
            ("Idempotency store", "in_progress"), ("Wire create_refund", "pending"), ("Self-check", "pending")])
    s.tool("write_file", {"TargetFile": "src/ledger/idempotency.py"}, 0.6)
    s.think(1544, 2930, 11)
    s.tool("run_command", {"CommandLine": "python -m pytest tests/ledger -q -x"}, 4.1,
           error="command denied by permissions: python -m pytest (not in allow list)")
    s.think(212, 640, 4)
    s.tool("view_file", {"AbsolutePath": "src/ledger/idempotency.py"}, 0.2)
    s.tool("replace_file_content", {"TargetFile": "src/ledger/idempotency.py"}, 0.4)
    s.tool("wait", {"Seconds": 30}, 30.0)
    s.tool("view_file", {"AbsolutePath": ".git/agy-fleet/boards/refunds/msgs/1209-ledger-tests-question.md"}, 0.2)
    s.think(388, 1170, 7)
    s.tool("write_file", {"TargetFile": ".git/agy-fleet/boards/refunds/msgs/1211-ledger-api-reply.md"}, 0.2)
    s.plan([("Read flow", "completed"), ("Post signatures", "completed"),
            ("Idempotency store", "completed"), ("Wire create_refund", "in_progress"), ("Self-check", "pending")])
    s.tool("replace_file_content", {"TargetFile": "src/ledger/refunds.py"}, 0.7)
    s.tool("replace_file_content", {"TargetFile": "src/ledger/refunds.py"}, 0.9)
    s.think(1102, 2380, 12)
    s.tool("edit_file", {"TargetFile": "src/db/migrations/0043_idempotency_keys.sql"}, 0.3)
    s.tool("run_command", {"CommandLine": "git diff --stat"}, 0.5)
    s.tool("grep_search", {"Query": "Idempotency-Key", "SearchPath": "src"}, 0.8, done=False)
    return s


def ledger_tests():
    s = Script("ledger-tests"); s.user(); s.think(260, 900)
    s.plan([("Wait for signatures", "in_progress"), ("Replay tests", "pending"), ("Concurrency test", "pending"),
            ("Conflict (409) test", "pending")])
    s.tool("view_file", {"AbsolutePath": ".git/agy-fleet/boards/refunds/BOARD.md"}, 0.2)
    s.tool("list_dir", {"DirectoryPath": "tests/ledger"}, 0.2)
    s.tool("view_file", {"AbsolutePath": "tests/ledger/conftest.py"}, 0.3)
    s.tool("wait", {"Seconds": 30}, 30.0)
    s.tool("view_file", {"AbsolutePath": ".git/agy-fleet/boards/refunds/msgs/1201-ledger-api-signatures.md"}, 0.2)
    s.think(840, 2120, 10)
    s.tool("write_file", {"TargetFile": "tests/ledger/test_refund_idempotency.py"}, 0.5)
    s.tool("write_file", {"TargetFile": ".git/agy-fleet/boards/refunds/msgs/1209-ledger-tests-question.md"}, 0.2)
    s.tool("wait", {"Seconds": 30}, 30.0)
    s.tool("view_file", {"AbsolutePath": ".git/agy-fleet/boards/refunds/msgs/1211-ledger-api-reply.md"}, 0.2)
    s.think(1320, 1900, 12)
    s.tool("replace_file_content", {"TargetFile": "tests/ledger/test_refund_idempotency.py"}, 0.6)
    s.tool("wait", {"Seconds": 30}, 30.0, done=False)
    return s


DOCS_REPORT = """SUMMARY
Documented the `Idempotency-Key` header for `POST /v1/refunds`: semantics, the 24 h key retention window,
the 409 response for a reused key with a different body, and a replay example.

FILES CHANGED
- `docs/api/refunds.md`: new section *Idempotent requests*, updated the request/response table
- `docs/api/errors.md`: added `idempotency_key_conflict` (409)

VERIFICATION
- `mkdocs build --strict`: not run (not in my allowed commands). All links checked by hand against `docs/`.

OPEN ISSUES
- The retention window (24 h) is taken from the task; confirm it matches `IDEMPOTENCY_TTL` once ledger-api lands.

STATUS: COMPLETE
"""


def docs_sync():
    s = Script("docs-sync"); s.user(); s.think(180, 420)
    s.tool("view_file", {"AbsolutePath": "docs/api/refunds.md"}, 0.2)
    s.tool("view_file", {"AbsolutePath": "docs/api/errors.md"}, 0.2)
    s.tool("grep_search", {"Query": "409", "SearchPath": "docs/api"}, 0.4)
    s.think(1210, 980, 9)
    s.tool("replace_file_content", {"TargetFile": "docs/api/refunds.md"}, 0.4)
    s.tool("edit_file", {"TargetFile": "docs/api/errors.md"}, 0.3)
    s.think(520, 300, 5)
    s.result("SUCCESS", DOCS_REPORT)
    return s


def perf_audit():
    s = Script("perf-audit"); s.user(); s.think(300, 1500)
    s.tool("view_file", {"AbsolutePath": "src/settlement/batch.py"}, 0.3)
    s.tool("run_command", {"CommandLine": "git log --oneline v2.14..HEAD -- src/settlement"}, 0.6)
    s.tool("run_command", {"CommandLine": "python -m cProfile -o prof.out scripts/settle_sample.py"}, 0.1,
           error="denied: python -m cProfile (approval required in headless mode)")
    s.result("SUCCESS", "", denied=[{"tool": "run_command", "command": "python -m cProfile -o prof.out scripts/settle_sample.py"}])
    return s


def flaky_ci():
    s = Script("flaky-ci"); s.user(); s.think(240, 1100)
    s.tool("view_file", {"AbsolutePath": "tests/webhooks/test_retry.py"}, 0.3)
    s.tool("grep_search", {"Query": "sleep(", "SearchPath": "tests/webhooks"}, 0.5)
    s.tool("run_command", {"CommandLine": "python -m pytest tests/webhooks -q --count 50"}, 0, done=False)
    return s


BOARD_MSGS = [
    (330, "1201-ledger-api-signatures.md", "ledger-api", "ledger-tests", "signatures for idempotent refunds",
     "```python\n# src/ledger/idempotency.py\nclass IdempotencyStore:\n    def get(self, key: str) -> StoredResponse | None: ...\n"
     "    def put(self, key: str, body_hash: str, resp: StoredResponse, ttl: int = 86_400) -> None: ...\n\n"
     "class IdempotencyConflict(Exception):  # same key, different body -> HTTP 409\n    ...\n\n"
     "# src/ledger/refunds.py\ndef create_refund(req: RefundRequest, *, idempotency_key: str | None) -> Refund: ...\n```\n"
     "Replays return the **stored** `Refund` (same `id`, same `created_at`). No second ledger entry."),
    (520, "1205-orchestrator-scope.md", "orchestrator", "all", "scope: no schema changes outside 0043",
     "One migration only (`0043_idempotency_keys.sql`). ledger-tests: use the `ledger_db` fixture, not a live DB."),
    (700, "1209-ledger-tests-question.md", "ledger-tests", "ledger-api", "concurrent replay: lock or unique index?",
     "For two concurrent requests with the same key, which one wins? I want to assert exactly one ledger row. "
     "Is that guaranteed by a row lock or by a unique index on `key`?"),
    (790, "1211-ledger-api-reply.md", "ledger-api", "ledger-tests", "re: concurrent replay: unique index",
     "Unique index on `idempotency_keys.key`; the loser catches `IntegrityError` and returns the winner's stored "
     "response. Assert: 1 ledger row, both responses equal, both `200`."),
]


def write_prompt(d: Path, aid: str):
    a = AGENTS[aid]
    pre = (f"You are Gemini delegate agent `{aid}`, working for an orchestrator (Claude).\n"
           f"Workspace: {REPO_LABEL}.agents/{aid} (write only here) ...\n\n")
    (d / "run1.prompt.txt").write_text(pre + f"# Task\n\n## {a['task']}\n\n{a['body']}\n", encoding="utf-8")


def build(root: Path):
    fleet = root / ".agy-fleet"
    for aid, a in AGENTS.items():
        d = fleet / "agents" / aid
        d.mkdir(parents=True)
        meta = {"id": aid, "created": T0 + a["start"], "model": a["model"], "stall_timeout": 900,
                "workspace": f"{REPO_LABEL}.agents/{aid}", "base": "4f1c2a9e7b",
                "task_head": "# " + a["task"], "boards": [BOARD] if aid.startswith("ledger") else [],
                "runs": [{"n": 1, "started": T0 + a["start"]}]}
        (d / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
        (d / "run1.ndjson").write_text("", encoding="utf-8")
        write_prompt(d, aid)
    b = fleet / "boards" / BOARD
    (b / "msgs").mkdir(parents=True)
    (b / "board.json").write_text(json.dumps({"name": BOARD, "members": ["ledger-api", "ledger-tests"], "mode": "open"}))
    return fleet


def timeline():
    ev = []
    for s in (ledger_api(), ledger_tests(), docs_sync(), perf_audit(), flaky_ci()):
        ev += [(t, "nd", s.aid, line) for t, line in s.lines]
    for t, f, frm, to, subj, body in BOARD_MSGS:  # a message appears when its author's write_file finishes
        t = next((et for et, kind, _, line in ev if f in line and '"DONE"' in line), t)
        ev.append((t, "msg", f, (frm, to, subj, body)))
    return sorted(ev, key=lambda e: e[0])


def files_text(tmp: Path) -> str:
    """real `git status` / `git diff --stat` output from a scratch repo with ledger-api's changes"""
    r = tmp / "ws"
    r.mkdir()
    g = lambda *a: subprocess.run(["git", "-C", str(r), *a], capture_output=True, text=True).stdout  # noqa: E731
    g("init", "-q"); g("config", "user.email", "demo@example.com"); g("config", "user.name", "demo")
    (r / "src/ledger").mkdir(parents=True); (r / "src/db/migrations").mkdir(parents=True)
    base = "".join(f"def f{i}():\n    return {i}\n" for i in range(60))
    (r / "src/ledger/refunds.py").write_text(base)
    g("add", "-A"); g("commit", "-qm", "base")
    sha = g("rev-parse", "HEAD").strip()
    (r / "src/ledger/refunds.py").write_text(base.replace("return 1", "return store.replay(key) or 1")
                                             + "".join(f"# idempotent path {i}\n" for i in range(31)))
    (r / "src/ledger/idempotency.py").write_text("".join(f"line {i}\n" for i in range(88)))
    (r / "src/db/migrations/0043_idempotency_keys.sql").write_text("".join(f"-- {i}\n" for i in range(14)))
    g("add", "-N", ".")
    return ("git status --short:\n" + g("status", "--short") +
            f"\ngit diff --stat {sha[:10]}:\n" + g("diff", "--stat", sha))


async def main():
    OUT.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        events = timeline()
        global T0
        T0 = REAL_NOW - max(e[0] for e in events) - 12
        clock.now = T0
        fleet = build(tmp)
        app = agyconsole.AgentConsole(tmp)
        async with app.run_test(size=(168, 46)) as pilot:
            app.console.width = 168      # headless consoles default to 80 columns; a real terminal is wider
            app.sub_title = REPO_LABEL
            for t, kind, who, payload in events:
                clock.now = T0 + t
                if kind == "nd":
                    with open(fleet / "agents" / who / "run1.ndjson", "a", encoding="utf-8") as fh:
                        fh.write(payload + "\n")
                elif kind == "msg":
                    frm, to, subj, body = payload
                    (fleet / "boards" / BOARD / "msgs" / who).write_text(
                        f"from: {frm}\nto: {to}\nsubject: {subj}\n\n{body}\n", encoding="utf-8")
                app.refresh_all()
            end = T0 + max(e[0] for e in events)
            for aid, code in (("docs-sync", {"code": 0}), ("perf-audit", {"code": 0}),
                              ("flaky-ci", {"code": -9, "stalled": True})):
                (fleet / "agents" / aid / "run1.exit.json").write_text(json.dumps({**code, "ended": end - 30}))
            clock.now = REAL_NOW
            app._files_cache["ledger-api"] = (REAL_NOW + 3600, files_text(tmp))
            app.refresh_all()
            await pilot.pause()

            table = app.query_one("#agents", agyconsole.DataTable)

            async def shot(aid, tab, name):
                keys = [str(k.value) for k in table.rows]
                table.move_cursor(row=keys.index(aid))
                await pilot.pause()
                app.action_tab(tab)
                app.refresh_static()
                await pilot.pause(0.3)
                app.save_screenshot(filename=f"{name}.svg", path=str(OUT))
                print("wrote", OUT / f"{name}.svg")

            await shot("ledger-api", "activity", "activity")
            await shot("ledger-tests", "board", "board")
            await shot("docs-sync", "report", "report")
            await shot("ledger-api", "files", "files")


if __name__ == "__main__":
    asyncio.run(main())
