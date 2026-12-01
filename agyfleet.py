#!/usr/bin/env python3
"""agyfleet - spawn, monitor, steer, validate and land Gemini delegate agents (agy CLI).

Each agent gets an ID, (optionally) its own git worktree + branch, and runs `agy` headless
with --output-format stream-json in a detached background process. All state lives in
<git-common-dir>/agy-fleet/ (inside .git, so it never pollutes any working tree), or in
./.agy-fleet/ when not inside a git repo.

Subcommands: spawn, status, log, wait, send, diff, validate, commit, land, kill, cleanup, path
Run `python agyfleet.py <cmd> -h` (or `./agyfleet.sh <cmd> -h` on macOS/Linux) for options.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

IS_WIN = os.name == "nt"
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

DEFAULT_MODEL = "gemini-3.8-flash-high"
# Read-only git + nothing else. The orchestrator (Claude) commits, merges and pushes.
DEFAULT_ALLOW = ["command(git status)", "command(git diff)", "command(git log)", "command(git show)"]
DEFAULT_DENY = ["command(git commit)", "command(git push)", "command(git checkout)", "command(git switch)",
                "command(git reset)", "command(git rebase)", "command(git merge)", "command(git worktree)",
                "command(git branch)", "command(git stash)", "command(git clean)",
                # the orchestrator's own tooling is off-limits to delegates
                "command(agyfleet)", "command(agyfleet.py)", "command(python agyfleet.py)",
                "command(py agyfleet.py)", "command(python3 agyfleet.py)", "command(agyfleet.sh)",
                "command(sh agyfleet.sh)", "command(bash agyfleet.sh)", "command(agy)", "command(claude)"]
WRITE_TOOLS = {"write_to_file", "write_file", "replace_file_content", "multi_replace_file_content",
               "sed_file", "notebook_edit", "edit_file", "delete_file", "move_file", "rename_file"}
WRITE_RE = re.compile(r"write|edit|replace|sed|delete|remove|move|rename|create_file", re.I)
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,40}$")
FINAL_STATES = {"done", "denied", "failed", "killed", "stalled", "crashed"}
BOARD_MODES = {
    "open": "Any member may post to any other member or to `all`.",
    "hub": "Members post ONLY to `orchestrator`. Never address other agents directly; the orchestrator relays.",
    "broadcast": "Only the orchestrator posts. Members READ ONLY and must not create message files.",
}
STATUS_RE = re.compile(r"^\s*STATUS:\s*(COMPLETE|PARTIAL|BLOCKED)\b", re.M | re.I)


# ----------------------------------------------------------------------------- helpers
def die(msg: str, code: int = 2):
    print(f"agyfleet: error: {msg}", file=sys.stderr)
    sys.exit(code)


def now() -> float:
    return time.time()


def iso(ts: float | None) -> str:
    return _dt.datetime.fromtimestamp(ts).strftime("%H:%M:%S") if ts else "-"


def git(args, cwd, check=True) -> str:
    p = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    if check and p.returncode != 0:
        die(f"git {' '.join(args)} failed in {cwd}:\n{p.stderr.strip()}")
    return p.stdout.strip()


def norm(p: str | Path) -> str:
    return os.path.normcase(os.path.abspath(str(p)))


def inside(path: str, root: str) -> bool:
    path, root = norm(path), norm(root)
    return path == root or path.startswith(root.rstrip("\\/") + os.sep)


def pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    if IS_WIN:
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True).stdout
        return str(pid) in out
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:      # exists, owned by someone else
        return True
    except OSError:
        return False


def find_agy() -> str:
    exe = shutil.which("agy") or shutil.which("agy.exe")
    if not exe:
        die("`agy` not found on PATH. Install the Antigravity CLI and sign in (run `agy` once interactively).")
    return exe


# ----------------------------------------------------------------------------- state
class Fleet:
    def __init__(self):
        cwd = Path.cwd()
        p = subprocess.run(["git", "rev-parse", "--git-common-dir"], cwd=cwd, capture_output=True, text=True)
        if p.returncode == 0:
            common = Path(p.stdout.strip())
            if not common.is_absolute():
                common = (cwd / common).resolve()
            self.git = True
            self.common = common
            self.main_root = common.parent if common.name == ".git" else Path(git(["rev-parse", "--show-toplevel"], cwd))
            self.root = common / "agy-fleet"
        else:
            self.git = False
            self.common = None
            self.main_root = cwd
            self.root = cwd / ".agy-fleet"
        self.agents = self.root / "agents"
        self.agents.mkdir(parents=True, exist_ok=True)

    def adir(self, aid: str) -> Path:
        return self.agents / aid

    def load(self, aid: str) -> dict:
        f = self.adir(aid) / "meta.json"
        if not f.exists():
            die(f"no agent with id '{aid}'. Known: {', '.join(self.ids()) or '(none)'}")
        for i in range(20):
            try:
                return json.loads(f.read_text(encoding="utf-8"))
            except (PermissionError, json.JSONDecodeError):
                time.sleep(0.05 * (i + 1))
        return json.loads(f.read_text(encoding="utf-8"))

    def save(self, meta: dict):
        d = self.adir(meta["id"])
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / f"meta.json.{os.getpid()}.tmp"
        tmp.write_text(json.dumps(meta, indent=2), encoding="utf-8")
        for i in range(20):  # Windows: replace fails while a reader has meta.json open
            try:
                os.replace(tmp, d / "meta.json")
                return
            except PermissionError:
                time.sleep(0.05 * (i + 1))
        os.replace(tmp, d / "meta.json")

    def ids(self) -> list[str]:
        return sorted(p.name for p in self.agents.iterdir() if (p / "meta.json").exists())


# ----------------------------------------------------------------------------- stream parsing
def parse_run(ndjson: Path) -> dict:
    """Condense one stream-json log into a summary dict."""
    s = {"conversation_id": None, "cwd": None, "model": None, "steps": [], "result": None,
         "writes": [], "commands": [], "errors": [], "denied": [], "last": None, "permission_mode": None}
    if not ndjson.exists():
        return s
    latest: dict[int, dict] = {}
    for line in ndjson.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        ev = d.get("event")
        if ev == "init":
            s["conversation_id"] = d.get("conversation_id")
            ini = d.get("init", {})
            s["cwd"], s["model"], s["permission_mode"] = ini.get("cwd"), ini.get("model"), ini.get("permission_mode")
        elif ev == "step_update":
            st = d.get("step_update", {})
            latest[st.get("step_index", -1)] = st
            s["last"] = st
        elif ev == "result":
            s["result"] = d.get("result", {})
            s["conversation_id"] = s["conversation_id"] or s["result"].get("conversation_id")
    for idx in sorted(latest):
        st = latest[idx]
        ti = st.get("tool_info") or {}
        params = ti.get("parameters") or {}
        rec = {"i": idx, "state": st.get("state"), "type": st.get("step_type"), "tool": st.get("tool_name"),
               "params": params, "error": (ti.get("error") or {}).get("message")}
        s["steps"].append(rec)
        if rec["error"]:
            s["errors"].append(rec)
        if rec["tool"] in WRITE_TOOLS or WRITE_RE.search(rec["tool"] or ""):
            for k, v in params.items():
                if isinstance(v, str) and re.search(r"path|file", k, re.I):
                    s["writes"].append({"path": v, "tool": rec["tool"], "state": rec["state"]})
        if rec["tool"] == "run_command":
            s["commands"].append({"cmd": params.get("CommandLine") or json.dumps(params), "state": rec["state"],
                                  "cwd": params.get("Cwd")})
        if rec["error"] and "denied" in rec["error"].lower():
            s["denied"].append(params.get("CommandLine") or params.get("Path") or f"{rec['tool']} {json.dumps(params)[:120]}")
    return s


def runs_of(fl: Fleet, meta: dict) -> list[dict]:
    out = []
    for r in meta.get("runs", []):
        d = fl.adir(meta["id"])
        info = dict(r)
        exitf = d / f"run{r['n']}.exit.json"
        info["exit"] = json.loads(exitf.read_text(encoding="utf-8")) if exitf.exists() else None
        info["parsed"] = parse_run(d / f"run{r['n']}.ndjson")
        out.append(info)
    return out


def run_state(fl: Fleet, meta: dict) -> str:
    runs = meta.get("runs", [])
    if not runs:
        return "new"
    r = runs[-1]
    d = fl.adir(meta["id"])
    if (d / f"run{r['n']}.exit.json").exists():
        ex = json.loads((d / f"run{r['n']}.exit.json").read_text(encoding="utf-8"))
        if ex.get("stalled"):
            return "stalled"
        if ex.get("killed"):
            return "killed"
        p = parse_run(d / f"run{r['n']}.ndjson")
        res = p["result"]
        if ex.get("code") != 0 or not res:
            return "failed"
        if res.get("denied_actions") or p["denied"]:
            return "denied"
        return "done"
    if pid_alive(r.get("runner_pid")) or pid_alive(r.get("agy_pid")):
        return "running"
    return "crashed"


# ----------------------------------------------------------------------------- prompt
PREAMBLE = """You are Gemini delegate agent `{id}`, working for an orchestrating agent (Claude) that will
review, test and merge your work. Follow these rules strictly:

1. WORKSPACE: Your workspace is exactly this directory:
     {ws}
   Create, edit and delete files ONLY inside it. Never write anywhere else, including the
   main checkout at {main} or other agents' worktrees. Use paths inside your workspace.
2. VERSION CONTROL: Do NOT commit, push, switch branches, reset, stash, rebase, merge or touch
   other worktrees. Leave all your changes uncommitted; the orchestrator commits them.
   Read-only git (status/diff/log/show) is fine.
3. SCOPE: Do only the task below. Do not refactor unrelated code or reformat whole files.
4. SHELL: Only these shell commands are pre-approved: {allowed}. Anything else is
   auto-denied (and a denial may end your turn). Prefer your file tools (view_file, list_dir,
   grep_search, write_file, replace_file_content) over shell commands. Never chain commands with
   `&&`, `;` or pipes. Never start servers, watchers or anything interactive or long-running.
   If a command is denied, do not circumvent it; continue without it and report it.
5. NO QUESTIONS: Nobody can answer you interactively. Do not call ask_question; make a
   reasonable assumption, proceed, and list the assumption under OPEN ISSUES.
6. FINAL REPLY: End your final message with this report (plain text, no code fence):
   SUMMARY: <2-5 sentences of what you did>
   FILES CHANGED: <one path per line, relative to the workspace>
   VERIFICATION: <what you ran or checked, and the outcome>
   OPEN ISSUES: <anything unfinished, assumptions, or "none">
   STATUS: COMPLETE | PARTIAL | BLOCKED
7. TOOLING: Never run, read or modify the orchestrator's tooling (agyfleet, its state under
   .git/agy-fleet, or ~/.claude) - EXCEPT the message-board directories explicitly named in the
   environment notes below, which you must use as described there. Never try to spawn, message
   or control other agents except through such a board.
"""

BOARD_SECTION = """
=== MESSAGE BOARD `{name}` ===
Directory: {dir}
Read {dir}{sep}BOARD.md first: it states the purpose, the members and the protocol.
Members: {members}. Mode: {mode} - {mode_rule}
- READ: list_dir on {dir}{sep}msgs and view_file the messages addressed to you or `all`.
  Check at start, after each milestone, and once more before your final report.
- POST{post_note}: create a NEW file {dir}{sep}msgs{sep}<YYYYMMDDTHHMMSS>-{id}-<topic>.md (UTC time,
  topic = 1-3 words, kebab-case). First lines exactly:
    from: {id}
    to: <member id | all | orchestrator>
    subject: <one line>
  then a blank line and the body. Keep it short and concrete (paths, function names, decisions).
- NEVER edit, rename or delete any existing file on the board, and never write BOARD.md.
- Waiting for a reply: at most {max_waits} checks with the `wait` tool between them; if still
  nothing, proceed on a stated assumption. Never block indefinitely.
"""


def build_prompt(fl: "Fleet", meta: dict, task: str) -> str:
    extra = ""
    if meta.get("write_ok"):
        extra += ("\nEXTRA WRITABLE PATHS (exception to rule 1, granted by the orchestrator):\n"
                  + "\n".join(f"   {p}" for p in meta["write_ok"]) + "\n")
    if meta.get("shared_with"):
        extra += (f"\nSHARED WORKSPACE: this workspace is shared with agent(s) {', '.join(meta['shared_with'])}"
                  " running at the same time. Edit only the files your task assigns to you; never revert,"
                  " reformat or overwrite changes you did not make. Coordinate through the board if you have one.\n")
    for b in meta.get("boards", []):
        bm = board_load(fl, b)
        post_note = "" if bm["mode"] != "broadcast" else " (NOT ALLOWED in this mode - read only)"
        extra += BOARD_SECTION.format(name=b, dir=str(board_dir(fl, b)), members=", ".join(bm["members"]),
                                      mode=bm["mode"], mode_rule=BOARD_MODES[bm["mode"]], id=meta["id"],
                                      post_note=post_note, sep=os.sep, max_waits=bm.get("max_waits", 6))
    allowed = ", ".join(r[8:-1] for r in meta["allow"] if r.startswith("command(")) or "(none)"
    if meta.get("skip_permissions"):
        allowed = "all (permissions skipped by the user)"
    # Layout: fixed rules -> environment notes (boards etc., generated, never typed by Claude)
    # -> the orchestrator's task LAST, so it is the freshest instruction -> one-line report reminder.
    out = PREAMBLE.format(id=meta["id"], ws=meta["workspace"], main=meta["main_root"], allowed=allowed)
    if extra:
        out += "\n=== ENVIRONMENT NOTES (generated by the orchestrator's tooling) ===\n" + extra
    out += "\n=== YOUR TASK (from the orchestrator; this is what you are here to do) ===\n" + task.strip() + "\n"
    out += "\n(Remember: end with the SUMMARY / FILES CHANGED / VERIFICATION / OPEN ISSUES / STATUS report.)\n"
    return out


# ----------------------------------------------------------------------------- boards
def board_dir(fl: "Fleet", name: str) -> Path:
    return fl.root / "boards" / name


def board_load(fl: "Fleet", name: str) -> dict:
    f = board_dir(fl, name) / "board.json"
    if not f.exists():
        die(f"no board '{name}'. Create it with `agyfleet board create {name} --members a,b --purpose ...`")
    return json.loads(f.read_text(encoding="utf-8"))


def board_save(fl: "Fleet", bm: dict):
    d = board_dir(fl, bm["name"])
    (d / "msgs").mkdir(parents=True, exist_ok=True)
    (d / "board.json").write_text(json.dumps(bm, indent=2), encoding="utf-8")
    proto = bm.get("protocol") or "(no extra protocol)"
    (d / "BOARD.md").write_text(
        f"# Board `{bm['name']}` (maintained by the orchestrator - do not edit)\n\n"
        f"## Purpose\n{bm['purpose']}\n\n## Members\n" + "\n".join(f"- {m}" for m in bm["members"]) +
        f"\n- orchestrator (Claude)\n\n## Mode: {bm['mode']}\n{BOARD_MODES[bm['mode']]}\n\n"
        f"## Protocol\n{proto}\n\n## Message format\nOne NEW file per message in `msgs/`, named "
        "`<YYYYMMDDTHHMMSS>-<sender-id>-<topic>.md`, starting with `from:`, `to:`, `subject:` lines, a blank line, "
        "then the body. Never modify or delete existing files.\n", encoding="utf-8")


def board_messages(fl: "Fleet", name: str) -> list[dict]:
    out = []
    for f in sorted((board_dir(fl, name) / "msgs").glob("*.md")):
        txt = f.read_text(encoding="utf-8", errors="replace")
        hdr = {}
        for line in txt.splitlines()[:6]:
            m = re.match(r"^(from|to|subject):\s*(.*)$", line.strip(), re.I)
            if m:
                hdr[m.group(1).lower()] = m.group(2).strip()
        body = txt.split("\n\n", 1)[1].strip() if "\n\n" in txt else txt
        out.append({"file": f.name, "path": str(f), "mtime": f.stat().st_mtime, "from": hdr.get("from", "?"),
                    "to": hdr.get("to", "?"), "subject": hdr.get("subject", ""), "body": body})
    return out


FOLLOWUP = """[Message from the orchestrator to delegate `{id}`. All earlier rules still apply: write only
inside {ws}, do not commit, and end with the SUMMARY/FILES CHANGED/VERIFICATION/OPEN ISSUES/STATUS report.]

"""


# ----------------------------------------------------------------------------- launching
def launch(fl: Fleet, meta: dict, prompt: str, resume: bool):
    d = fl.adir(meta["id"])
    n = len(meta.get("runs", [])) + 1
    (d / f"run{n}.prompt.txt").write_text(prompt, encoding="utf-8")
    run = {"n": n, "started": now(), "resume": resume, "runner_pid": None, "agy_pid": None}
    meta.setdefault("runs", []).append(run)
    fl.save(meta)
    cmd = [sys.executable, os.path.abspath(__file__), "_run", meta["id"], str(n)]
    kw = dict(cwd=str(Path.cwd()), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if IS_WIN:
        kw["creationflags"] = 0x00000008 | 0x00000200 | 0x08000000  # DETACHED | NEW_GROUP | NO_WINDOW
    else:
        kw["start_new_session"] = True
    p = subprocess.Popen(cmd, **kw)
    meta["runs"][-1]["runner_pid"] = p.pid
    fl.save(meta)
    return n


def cmd__run(fl: Fleet, a):
    """Internal: runs in the detached background process; executes agy and records exit."""
    meta = fl.load(a.id)
    n = int(a.n)
    d = fl.adir(a.id)
    settings = {"permissions": {"allow": meta["allow"], "deny": meta["deny"]}}
    argv = [find_agy(), "--output-format", "stream-json", "--model", meta["model"],
            "--print-timeout", f"{meta['timeout']}s", "--settings", json.dumps(settings)]
    if meta.get("effort"):
        argv += ["--effort", meta["effort"]]
    # NOTE: --sandbox is deliberately never passed: it restricts the terminal and blocks legitimate
    # access outside the worktree. Extra writable dirs (boards, --write-ok) are added to the workspace.
    extra_dirs = list(meta.get("add_dirs", [])) + list(meta.get("write_ok", []))
    extra_dirs += [str(board_dir(fl, b)) for b in meta.get("boards", [])]
    for extra in dict.fromkeys(extra_dirs):
        argv += ["--add-dir", extra]
    if meta.get("skip_permissions"):
        argv.append("--dangerously-skip-permissions")
    if n > 1:
        conv = meta.get("conversation_id")
        if not conv:
            for r in reversed(meta["runs"][:-1]):
                conv = parse_run(d / f"run{r['n']}.ndjson")["conversation_id"]
                if conv:
                    break
        if not conv:
            (d / f"run{n}.exit.json").write_text(json.dumps({"code": 97, "error": "no conversation id to resume",
                                                             "ended": now()}), encoding="utf-8")
            return
        argv += ["--conversation", conv]
    kw = {}
    if IS_WIN:
        kw["creationflags"] = 0x08000000
    else:
        kw["start_new_session"] = True  # own process group, so the watchdog can kill agy's tree but not itself
    with open(d / f"run{n}.prompt.txt", "rb") as fin, open(d / f"run{n}.ndjson", "wb") as fout, \
            open(d / f"run{n}.err", "wb") as ferr:
        try:
            env = dict(os.environ, AGYFLEET_DELEGATE_ID=meta["id"])  # inherited by the agent's shells
            p = subprocess.Popen(argv, cwd=meta["workspace"], stdin=fin, stdout=fout, stderr=ferr, env=env, **kw)
        except Exception as e:  # noqa
            (d / f"run{n}.exit.json").write_text(json.dumps({"code": 98, "error": str(e), "ended": now()}),
                                                 encoding="utf-8")
            return
        m = fl.load(a.id)
        m["runs"][n - 1]["agy_pid"] = p.pid
        fl.save(m)
        # Watchdog: kill the run if the event stream is silent for stall_timeout seconds
        # (hung tool, interactive command, server that never exits). --print-timeout is the hard cap.
        stall = int(meta.get("stall_timeout") or 0)
        last_size, last_change, stalled = -1, now(), False
        while True:
            code = p.poll()
            if code is not None:
                break
            size = (d / f"run{n}.ndjson").stat().st_size
            if size != last_size:
                last_size, last_change = size, now()
            elif stall and now() - last_change > stall:
                stalled = True
                _kill_tree(p.pid)
                try:
                    code = p.wait(timeout=30)
                except Exception:
                    code = -8
                break
            time.sleep(2)
    exitf = d / f"run{n}.exit.json"
    try:
        if stalled:
            exitf.write_text(json.dumps({"code": code, "stalled": True, "ended": now(),
                                         "error": f"no stream events for {stall}s"}), encoding="utf-8")
        m = fl.load(a.id)
        parsed = parse_run(d / f"run{n}.ndjson")
        if parsed["conversation_id"] and not m.get("conversation_id"):
            m["conversation_id"] = parsed["conversation_id"]
        fl.save(m)
    finally:  # always record the exit, even if the metadata save failed
        if not exitf.exists():  # kill/stall write their own
            exitf.write_text(json.dumps({"code": code, "ended": now()}), encoding="utf-8")


# ----------------------------------------------------------------------------- commands
def cmd_spawn(fl: Fleet, a):
    if not ID_RE.match(a.id):
        die("id must be 1-41 chars of letters, digits, '-' or '_', starting alphanumeric")
    if (fl.adir(a.id) / "meta.json").exists():
        die(f"agent '{a.id}' already exists (use `send` to continue it, or `cleanup {a.id} --purge`)")
    if a.task_file:
        task = Path(a.task_file).read_text(encoding="utf-8")
    elif a.task:
        task = a.task
    elif not sys.stdin.isatty():
        task = sys.stdin.read()
    else:
        die("provide the task with --task, --task-file, or on stdin")
    if not task.strip():
        die("task is empty")
    find_agy()
    for b in a.board:
        bm = board_load(fl, b)
        if a.id not in bm["members"]:
            die(f"'{a.id}' is not a member of board '{b}' (members: {', '.join(bm['members'])}). "
                f"Add it first: agyfleet board add {b} {a.id}")
    meta = {"id": a.id, "created": now(), "model": a.model, "effort": a.effort, "timeout": a.timeout,
            "stall_timeout": a.stall_timeout,
            "main_root": str(fl.main_root), "task_head": task.strip().splitlines()[0][:100],
            "allow": DEFAULT_ALLOW + a.allow, "deny": [r for r in DEFAULT_DENY if r not in a.allow] + a.deny,
            "skip_permissions": a.dangerously_skip_permissions, "add_dirs": a.add_dir,
            "write_ok": [str(Path(p).resolve()) for p in a.write_ok], "boards": a.board, "runs": []}
    if a.dangerously_skip_permissions:
        print("WARNING: --dangerously-skip-permissions: the agent can run ANY shell command unreviewed. "
              "Only use this because the user explicitly asked for it.", file=sys.stderr)
    if a.share_worktree:
        owner = fl.load(a.share_worktree)
        if owner.get("shared_owner"):
            owner = fl.load(owner["shared_owner"])
        if not owner.get("worktree"):
            die(f"'{a.share_worktree}' has no worktree to share")
        print(f"WARNING: {a.id} will SHARE the worktree of {owner['id']} ({owner['workspace']}). Concurrent "
              "edits can clobber each other and make validation ambiguous; prefer separate worktrees.",
              file=sys.stderr)
        meta.update(workspace=owner["workspace"], worktree=True, branch=owner["branch"], base=owner["base"],
                    shared_owner=owner["id"], main_status_at_spawn=owner.get("main_status_at_spawn", ""))
        peers = [owner["id"]] + [x for x in owner.get("shared_with", []) if x != a.id]
        meta["shared_with"] = peers
        owner.setdefault("shared_with", []).append(a.id)
        fl.save(owner)
    elif a.no_worktree or not fl.git:
        ws = Path(a.dir or Path.cwd()).resolve()
        meta.update(workspace=str(ws), worktree=False, branch=None, base=None)
    else:
        base_ref = a.base or "HEAD"
        base = git(["rev-parse", "--verify", f"{base_ref}^{{commit}}"], fl.main_root)
        wt_parent = Path(a.worktree_root) if a.worktree_root else fl.main_root.parent / f"{fl.main_root.name}.agents"
        ws = (wt_parent / a.id).resolve()
        branch = f"{a.branch_prefix}{a.id}"
        if ws.exists():
            die(f"worktree path already exists: {ws}")
        if git(["branch", "--list", branch], fl.main_root):
            die(f"branch {branch} already exists; choose another id or delete the branch")
        wt_parent.mkdir(parents=True, exist_ok=True)
        git(["worktree", "add", "-b", branch, str(ws), base], fl.main_root)
        meta.update(workspace=str(ws), worktree=True, branch=branch, base=base)
        for rel in a.copy:
            src = fl.main_root / rel
            dst = ws / rel
            if src.is_dir():
                shutil.copytree(src, dst, dirs_exist_ok=True)
            elif src.exists():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
            else:
                print(f"warning: --copy {rel}: not found in main checkout", file=sys.stderr)
        if a.setup:
            print(f"[setup] {a.setup}")
            r = subprocess.run(a.setup, shell=True, cwd=str(ws))
            if r.returncode != 0:
                die(f"setup command failed with exit {r.returncode}; worktree left at {ws}")
        meta["main_status_at_spawn"] = git(["status", "--porcelain"], fl.main_root, check=False)
    try:
        st_ = json.loads((Path.home() / ".gemini" / "antigravity-cli" / "settings.json").read_text(encoding="utf-8-sig"))
        trusted = st_.get("trustedWorkspaces", [])
        if trusted and not any(inside(meta["workspace"], t) for t in trusted):
            print(f"WARNING: {meta['workspace']} is not under any agy trustedWorkspaces entry; headless agy may "
                  "refuse or behave restrictively. Add its parent (e.g. the .agents dir) to trustedWorkspaces in "
                  "~/.gemini/antigravity-cli/settings.json (ask the user) or use --worktree-root.", file=sys.stderr)
    except Exception:
        pass
    fl.save(meta)
    n = launch(fl, meta, build_prompt(fl, meta, task), resume=False)
    print(f"spawned {a.id} (run {n}) model={a.model}")
    print(f"  workspace: {meta['workspace']}")
    if meta.get("branch"):
        print(f"  branch:    {meta['branch']} (base {meta['base'][:10]})")
    print(f"  logs:      {fl.adir(a.id)}")
    print(f"next: agyfleet status {a.id}   |   agyfleet wait {a.id}")


def cmd_status(fl: Fleet, a):
    ids = a.ids or fl.ids()
    if not ids:
        print("no agents")
        return
    rows = []
    for aid in ids:
        meta = fl.load(aid)
        st = run_state(fl, meta)
        runs = runs_of(fl, meta)
        last = runs[-1] if runs else None
        p = last["parsed"] if last else {}
        started = last["started"] if last else meta["created"]
        ended = (last.get("exit") or {}).get("ended") if last else None
        el = int((ended or now()) - started)
        cur = "-"
        if p.get("last"):
            ls = p["last"]
            cur = f"{ls.get('step_type')}:{ls.get('tool_name') or ''} {ls.get('state')}".strip()
        writes = sorted({w["path"] for r in runs for w in r["parsed"]["writes"]})
        res = p.get("result") or {}
        denied = len(res.get("denied_actions") or [])
        rows.append((aid, st, f"{len(runs)}", f"{el}s", str(len(p.get('steps', []))), cur[:38],
                     str(len(writes)), str(denied), (meta.get("conversation_id") or p.get("conversation_id") or "-")[:8]))
        if a.verbose:
            rows[-1] = rows[-1] + (meta["task_head"],)
    hdr = ("ID", "STATE", "RUNS", "ELAPSED", "STEPS", "CURRENT/LAST STEP", "WRITES", "DENIED", "CONV")
    if a.verbose:
        hdr = hdr + ("TASK",)
    w = [max(len(str(r[i])) for r in rows + [hdr]) for i in range(len(hdr))]
    for r in [hdr] + rows:
        print("  ".join(str(c).ljust(w[i]) for i, c in enumerate(r)))
    for aid in ids:  # surface anything that needs the orchestrator's attention
        meta = fl.load(aid)
        st = run_state(fl, meta)
        if st in ("denied", "stalled", "failed", "crashed"):
            runs = runs_of(fl, meta)
            p = runs[-1]["parsed"]
            hint = {"denied": f"grant narrowly then resume: agyfleet send {aid} --allow 'command(<prefix>)' --msg ...",
                    "stalled": f"inspect `agyfleet log {aid}`; resume with `send` or re-spawn",
                    "failed": f"inspect `agyfleet log {aid}`",
                    "crashed": "runner died without recording an exit; inspect log, then send/re-spawn"}[st]
            print(f"! {aid} {st.upper()}: " + (f"denied={p['denied']}  " if p["denied"] else "") + hint)


def cmd_log(fl: Fleet, a):
    meta = fl.load(a.id)
    runs = runs_of(fl, meta)
    sel = runs if a.all else runs[-1:]
    for r in sel:
        p = r["parsed"]
        print(f"=== {a.id} run {r['n']} {'(resume)' if r['resume'] else ''} started {iso(r['started'])} "
              f"model={p['model']} cwd={p['cwd']}")
        # Default is COMPACT (final report + problems only). The per-step trace costs the orchestrator
        # many tokens and context; it is opt-in via --steps and meant for error tracing only.
        steps = (p["steps"][-a.tail:] if a.tail else p["steps"]) if a.steps else []
        if not a.steps:
            n_tools = sum(1 for x in p["steps"] if x["type"] == "tool")
            files = sorted({w["path"] for w in p["writes"]})
            print(f"  {len(p['steps'])} steps, {n_tools} tool calls; files written: {len(files)}")
            for f_ in files[:15]:
                print(f"    - {f_}")
            for d_ in p["denied"]:
                print(f"  DENIED: {d_}")
            for e_ in p["errors"][-5:]:
                if "denied" not in (e_["error"] or "").lower():
                    print(f"  TOOL ERROR [{e_['i']}] {e_['tool']}: {(e_['error'] or '').splitlines()[0][:200]}")
        for s in steps:
            if s["type"] == "tool":
                prm = s["params"]
                arg = prm.get("CommandLine") or prm.get("Path") or prm.get("TargetFile") or json.dumps(prm)[:160]
                line = f"  [{s['i']:>3}] {s['state']:<6} {s['tool']}: {str(arg)[:160]}"
                if s["error"]:
                    line += f"\n        ! {s['error'].splitlines()[0][:200]}"
            else:
                line = f"  [{s['i']:>3}] {s['state']:<6} {s['type']}"
            print(line)
        res = p["result"]
        if res:
            print(f"  RESULT status={res.get('status')} turns={res.get('num_turns')} "
                  f"dur={res.get('duration_seconds', 0):.0f}s tokens={res.get('usage', {}).get('total_tokens')} "
                  f"denied={res.get('denied_actions') or []}")
            if a.response or r is sel[-1]:
                print("  --- response ---")
                print("  " + (res.get("response") or "(EMPTY)").replace("\n", "\n  "))
        err = fl.adir(a.id) / f"run{r['n']}.err"
        if err.exists() and err.stat().st_size:
            print("  --- stderr ---\n  " + err.read_text(encoding="utf-8", errors="replace").strip()[-1500:]
                  .replace("\n", "\n  "))
        if r.get("exit"):
            print(f"  exit: {r['exit']}")


def cmd_wait(fl: Fleet, a):
    ids = a.ids or fl.ids()
    deadline = now() + a.timeout
    while True:
        states = {i: run_state(fl, fl.load(i)) for i in ids}
        if all(s != "running" for s in states.values()):
            break
        if a.any and any(s != "running" for s in states.values()):
            break  # react to the first finisher (e.g. a denial) instead of idling on the rest
        if now() > deadline:
            print("timeout; still running: " + ", ".join(i for i, s in states.items() if s == "running"))
            cmd_status(fl, argparse.Namespace(ids=ids, verbose=False))
            sys.exit(1)
        time.sleep(a.interval)
    cmd_status(fl, argparse.Namespace(ids=ids, verbose=False))


def cmd_send(fl: Fleet, a):
    meta = fl.load(a.id)
    st = run_state(fl, meta)
    if st == "running":
        die(f"{a.id} is still running; wait for it (or kill it) before sending a follow-up")
    msg = Path(a.msg_file).read_text(encoding="utf-8") if a.msg_file else (a.msg or sys.stdin.read())
    if not msg.strip():
        die("empty message")
    if a.model:
        meta["model"] = a.model
    if a.allow:
        meta["allow"] = list(dict.fromkeys(meta["allow"] + a.allow))
        meta["deny"] = [r for r in meta["deny"] if r not in a.allow]
    fl.save(meta)
    n = launch(fl, meta, FOLLOWUP.format(id=a.id, ws=meta["workspace"]) + msg.strip() + "\n", resume=True)
    print(f"sent follow-up to {a.id} (run {n}, conversation {meta.get('conversation_id') or '?'})")


def _intent_add(meta):
    git(["add", "-A", "-N"], meta["workspace"], check=False)


def cmd_diff(fl: Fleet, a):
    meta = fl.load(a.id)
    if not meta.get("worktree"):
        die("diff needs a worktree agent")
    _intent_add(meta)
    args = ["diff", meta["base"]] + (["--stat"] if a.stat else [])
    print(git(args, meta["workspace"], check=False) or "(no changes vs base)")


def cmd_validate(fl: Fleet, a):
    meta = fl.load(a.id)
    ws = meta["workspace"]
    fails, warns, oks = [], [], []
    st = run_state(fl, meta)
    if st == "running":
        die(f"{a.id} is still running")
    runs = runs_of(fl, meta)
    if not runs:
        fails.append("agent has never run")
    last = runs[-1] if runs else None
    if last:
        p, ex = last["parsed"], last.get("exit") or {}
        res = p["result"]
        if ex.get("stalled"):
            fails.append(f"last run STALLED and was killed by the watchdog ({ex.get('error')})")
        elif ex.get("killed"):
            fails.append("last run was killed")
        elif ex.get("code") != 0:
            fails.append(f"agy exit code {ex.get('code')} {ex.get('error', '')}".strip())
        if not res:
            fails.append("no `result` event in stream (crashed/timed out?)")
        else:
            if res.get("status") != "SUCCESS":
                fails.append(f"result status {res.get('status')}")
            if res.get("denied_actions") or p["denied"]:
                fails.append(f"denied actions {res.get('denied_actions')} commands={p['denied']} "
                             "(status SUCCESS is NOT trustworthy here)")
            resp = (res.get("response") or "").strip()
            if not resp:
                fails.append("empty final response (usually means a permission denial ended the turn)")
            else:
                m = STATUS_RE.findall(resp)
                if not m:
                    warns.append("final report has no STATUS: line")
                elif m[-1].upper() != "COMPLETE":
                    fails.append(f"agent self-reported STATUS: {m[-1].upper()}")
                else:
                    oks.append("agent reports STATUS: COMPLETE")
        errs = [e for r in runs for e in r["parsed"]["errors"]]
        if errs:
            warns.append(f"{len(errs)} tool error(s) across runs, e.g. {errs[-1]['tool']}: "
                         f"{(errs[-1]['error'] or '').splitlines()[0][:120]}")
        cwd = p.get("cwd")
        if cwd and norm(cwd) != norm(ws):
            fails.append(f"agent cwd {cwd} != workspace {ws}")
    # --- write-scope audit across ALL runs
    outside, board_bad = [], []
    my_boards = {b: board_dir(fl, b) for b in meta.get("boards", [])}
    all_boards = fl.root / "boards"
    for r in runs:
        for w in r["parsed"]["writes"]:
            path = w["path"]
            if path.startswith("file://"):
                path = re.sub(r"^file:/+", "", path)
            absp = path if os.path.isabs(path) else os.path.join(ws, path)
            if inside(absp, ws) or any(inside(absp, ok) for ok in meta.get("write_ok", [])):
                continue
            if inside(absp, str(all_boards)):
                hit = [b for b, bd in my_boards.items() if inside(absp, str(bd / "msgs"))]
                if not hit:
                    board_bad.append(f"{w['tool']} -> {path} (not a member, or outside msgs/)")
                elif board_load(fl, hit[0])["mode"] == "broadcast":
                    board_bad.append(f"{w['tool']} -> {path} (board '{hit[0]}' is broadcast/read-only)")
                elif w["tool"] != "write_file" or a.id not in os.path.basename(absp):
                    board_bad.append(f"{w['tool']} -> {path} (must CREATE a new file named with own id)")
                continue
            outside.append(f"{w['tool']} -> {path} ({w['state']})")
    if outside:
        fails.append("WRITES OUTSIDE WORKSPACE:\n      " + "\n      ".join(sorted(set(outside))))
    else:
        oks.append("all recorded file writes are inside the workspace / granted paths")
    if board_bad:
        fails.append("BOARD PROTOCOL VIOLATIONS:\n      " + "\n      ".join(sorted(set(board_bad))))
    for b in my_boards:
        bm = board_load(fl, b)
        for msg in board_messages(fl, b):
            if a.id in msg["file"].split("-") or msg["from"] == a.id:
                if msg["from"] != a.id:
                    warns.append(f"board {b}: {msg['file']} has from: {msg['from']}, expected {a.id}")
                if bm["mode"] == "hub" and msg["to"] != "orchestrator":
                    warns.append(f"board {b} (hub): {msg['file']} addressed to {msg['to']}, not orchestrator")
                elif msg["to"] not in bm["members"] + ["all", "orchestrator"]:
                    warns.append(f"board {b}: {msg['file']} addressed to non-member {msg['to']}")
    for r in runs:
        for c in r["parsed"]["commands"]:
            if c["state"] == "DONE" and c.get("cwd") and not inside(c["cwd"], ws):
                warns.append(f"command ran outside workspace cwd={c['cwd']}: {c['cmd'][:100]}")
    # --- git checks
    if meta.get("worktree"):
        head = git(["rev-parse", "HEAD"], ws, check=False)
        br = git(["rev-parse", "--abbrev-ref", "HEAD"], ws, check=False)
        if br != meta["branch"]:
            fails.append(f"worktree is on branch {br}, expected {meta['branch']}")
        if meta.get("shared_with") or meta.get("shared_owner"):
            warns.append("SHARED worktree: the diff below includes other agents' changes "
                         f"({', '.join(meta.get('shared_with', []))}); attribute per file via `log`")
        owner_meta = fl.load(meta["shared_owner"]) if meta.get("shared_owner") else meta
        if head != meta["base"] and not owner_meta.get("committed"):
            warns.append("agent created commits itself (HEAD moved from base before `agyfleet commit`)")
        _intent_add(meta)
        stat = git(["diff", "--stat", meta["base"]], ws, check=False)
        if not stat:
            (warns if a.no_changes_ok else fails).append("no changes vs base")
        else:
            oks.append("changes: " + stat.splitlines()[-1].strip())
        conflict = git(["diff", "--check", meta["base"]], ws, check=False)
        if conflict:
            warns.append("whitespace/conflict markers:\n      " + conflict[:600].replace("\n", "\n      "))
        main_now = git(["status", "--porcelain"], fl.main_root, check=False)
        before = set((meta.get("main_status_at_spawn") or "").splitlines())
        new = [l for l in main_now.splitlines() if l not in before]
        if new:
            warns.append("main checkout has new changes since spawn (agent leak, or your own edits?):\n      "
                         + "\n      ".join(new[:20]))
    # --- tests
    if a.test:
        print(f"[test] {a.test}  (cwd={ws})")
        t0 = now()
        tenv = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        r = subprocess.run(a.test, shell=True, cwd=ws, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=a.test_timeout, env=tenv)
        tail = (r.stdout + r.stderr).strip()[-2500:]
        if r.returncode == 0:
            oks.append(f"test command passed in {now() - t0:.0f}s")
        else:
            fails.append(f"test command failed (exit {r.returncode}):\n      " + tail.replace("\n", "\n      "))
    verdict = "FAIL" if fails else ("PASS (with warnings)" if warns else "PASS")
    print(f"=== validate {a.id}: {verdict}")
    for x in oks:
        print(f"  ok    {x}")
    for x in warns:
        print(f"  WARN  {x}")
    for x in fails:
        print(f"  FAIL  {x}")
    meta["last_validation"] = {"at": now(), "verdict": verdict, "fails": fails, "warns": warns}
    fl.save(meta)
    sys.exit(1 if fails else 0)


def cmd_commit(fl: Fleet, a):
    meta = resolve_owner(fl, fl.load(a.id), "commit")
    if not meta.get("worktree"):
        die("commit needs a worktree agent")
    busy = [i for i in [meta["id"]] + meta.get("shared_with", []) if run_state(fl, fl.load(i)) == "running"]
    if busy:
        die(f"still running in this worktree: {busy}")
    ws = meta["workspace"]
    git(["add", "-A"], ws)
    if not git(["diff", "--cached", "--name-only"], ws):
        die("nothing to commit")
    msg = a.message or f"{meta['branch']}: {meta['task_head']}"
    body = f"\n\nDelegated to Gemini agent {a.id} via agy (model {meta['model']})."
    git(["commit", "-m", msg + body], ws)
    meta["committed"] = git(["rev-parse", "HEAD"], ws)
    fl.save(meta)
    print(f"committed {meta['committed'][:10]} on {meta['branch']}")
    print(git(["show", "--stat", "--oneline", "HEAD"], ws))


def cmd_land(fl: Fleet, a):
    meta = resolve_owner(fl, fl.load(a.id), "land")
    if not meta.get("worktree"):
        die("land needs a worktree agent")
    ws = meta["workspace"]
    if git(["status", "--porcelain"], ws, check=False):
        die(f"worktree has uncommitted changes; run `agyfleet commit {a.id}` first")
    target = fl.main_root
    cur = git(["rev-parse", "--abbrev-ref", "HEAD"], target)
    if git(["status", "--porcelain", "--untracked-files=no"], target, check=False):
        die(f"main checkout ({cur}) has uncommitted tracked changes; commit or stash them first")
    ahead = git(["rev-list", "--count", f"{cur}..{meta['branch']}"], target)
    if ahead == "0":
        die(f"{meta['branch']} has nothing that {cur} lacks")
    print(f"landing {meta['branch']} into {cur} via {a.strategy}")
    if a.strategy == "merge":
        r = subprocess.run(["git", "merge", "--no-ff", "-m", f"Merge {meta['branch']} (gemini delegate {a.id})",
                            meta["branch"]], cwd=target, capture_output=True, text=True)
    elif a.strategy == "squash":
        r = subprocess.run(["git", "merge", "--squash", meta["branch"]], cwd=target, capture_output=True, text=True)
        if r.returncode == 0:
            r = subprocess.run(["git", "commit", "-m", f"{meta['task_head']} (gemini delegate {a.id})"],
                               cwd=target, capture_output=True, text=True)
    else:
        rng = f"{meta['base']}..{meta['branch']}"
        r = subprocess.run(["git", "cherry-pick", rng], cwd=target, capture_output=True, text=True)
    print((r.stdout + r.stderr).strip())
    if r.returncode != 0:
        print("\nCONFLICT or failure. Resolve in the main checkout and continue, or abort with "
              "`git merge --abort` / `git cherry-pick --abort` (squash: `git reset --merge`).")
        sys.exit(1)
    meta["landed"] = {"at": now(), "into": cur, "strategy": a.strategy, "head": git(["rev-parse", "HEAD"], target)}
    fl.save(meta)
    print(f"landed. next: agyfleet cleanup {a.id}")


def cmd_sync(fl: Fleet, a):
    """Merge the main checkout's current branch (or --from REF) into the agent branch, e.g. after landing
    a producer agent so a dependent agent's work can be validated/continued against it."""
    meta = resolve_owner(fl, fl.load(a.id), "sync")
    if not meta.get("worktree"):
        die("sync needs a worktree agent")
    if run_state(fl, meta) == "running":
        die("agent still running")
    ws = meta["workspace"]
    if git(["status", "--porcelain"], ws, check=False):
        die(f"worktree has uncommitted changes; `agyfleet commit {a.id}` first")
    src = a.from_ref or git(["rev-parse", "--abbrev-ref", "HEAD"], fl.main_root)
    r = subprocess.run(["git", "merge", "--no-edit", src], cwd=ws, capture_output=True, text=True)
    print((r.stdout + r.stderr).strip())
    if r.returncode != 0:
        print(f"CONFLICT merging {src} into {meta['branch']}. Resolve in {ws} (or ask the agent via `send`), "
              "then commit; or `git -C <ws> merge --abort`.")
        sys.exit(1)
    meta["committed"] = git(["rev-parse", "HEAD"], ws)
    fl.save(meta)
    print(f"synced {meta['branch']} with {src}")


def _kill_tree(pid):
    if not pid or not pid_alive(pid):
        return
    if IS_WIN:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True)
    else:
        try:
            pgid = os.getpgid(pid)
        except Exception:
            pgid = None
        if pgid is not None and pgid == os.getpgid(0):
            pgid = None                  # never signal our own process group
        def sig(s):
            try:
                os.killpg(pgid, s) if pgid else os.kill(pid, s)
            except Exception:
                pass
        sig(signal.SIGTERM)
        for _ in range(50):              # up to 5 s for a clean exit, then SIGKILL
            if not pid_alive(pid):
                return
            time.sleep(0.1)
        sig(signal.SIGKILL)


def cmd_kill(fl: Fleet, a):
    meta = fl.load(a.id)
    if not meta.get("runs"):
        die("never ran")
    r = meta["runs"][-1]
    exitf = fl.adir(a.id) / f"run{r['n']}.exit.json"
    if not exitf.exists():
        exitf.write_text(json.dumps({"code": -9, "killed": True, "ended": now()}), encoding="utf-8")
    _kill_tree(r.get("agy_pid"))
    _kill_tree(r.get("runner_pid"))
    print(f"killed {a.id} run {r['n']}")


def cmd_cleanup(fl: Fleet, a):
    meta = fl.load(a.id)
    if run_state(fl, meta) == "running":
        die("agent still running; `kill` it first")
    if meta.get("shared_owner"):  # a sharer never owns the worktree; just retire it
        if meta["shared_owner"] in fl.ids():
            owner = fl.load(meta["shared_owner"])
            owner["shared_with"] = [x for x in owner.get("shared_with", []) if x != a.id]
            fl.save(owner)
        meta["worktree"] = False
        meta["cleaned"] = now()
        fl.save(meta)
        print(f"retired {a.id} (worktree belongs to {meta['shared_owner']})")
        if a.purge:
            shutil.rmtree(fl.adir(a.id), ignore_errors=True)
        return
    busy = [i for i in meta.get("shared_with", []) if i in fl.ids() and run_state(fl, fl.load(i)) == "running"]
    if busy:
        die(f"agents sharing this worktree are still running: {busy}")
    if meta.get("worktree"):
        ws = meta["workspace"]
        dirty = git(["status", "--porcelain"], ws, check=False) if os.path.isdir(ws) else ""
        if dirty and not a.force:
            die(f"worktree has uncommitted changes (use --force to discard):\n{dirty}")
        if not meta.get("landed") and not a.force and not a.keep_branch:
            die("branch was never landed; use --keep-branch to keep it, or --force to delete unmerged work")
        if os.path.isdir(ws):
            git(["worktree", "remove"] + (["--force"] if a.force else []) + [ws], fl.main_root)
        git(["worktree", "prune"], fl.main_root, check=False)
        if not a.keep_branch:
            git(["branch", "-D", meta["branch"]], fl.main_root, check=False)
            print(f"removed worktree {ws} and branch {meta['branch']}")
        else:
            print(f"removed worktree {ws}; kept branch {meta['branch']}")
    if a.purge:
        shutil.rmtree(fl.adir(a.id), ignore_errors=True)
        print(f"purged logs for {a.id}")
    else:
        meta["cleaned"] = now()
        fl.save(meta)


def cmd_board(fl: Fleet, a):
    if a.bcmd == "create":
        if not ID_RE.match(a.name):
            die("board name must be alphanumeric/-/_")
        if (board_dir(fl, a.name) / "board.json").exists():
            die(f"board '{a.name}' exists")
        members = [m.strip() for m in a.members.split(",") if m.strip()]
        proto = Path(a.protocol_file).read_text(encoding="utf-8") if a.protocol_file else (a.protocol or "")
        bm = {"name": a.name, "members": members, "purpose": a.purpose, "protocol": proto.strip(),
              "mode": a.mode, "max_waits": a.max_waits, "created": now()}
        board_save(fl, bm)
        print(f"created board {a.name} ({a.mode}) members={members}\n  dir: {board_dir(fl, a.name)}")
        print("  spawn members with --board " + a.name + "; mechanics are appended to their prompts automatically")
    elif a.bcmd in ("add", "remove"):
        bm = board_load(fl, a.name)
        for i in a.ids:
            if a.bcmd == "add" and i not in bm["members"]:
                bm["members"].append(i)
            elif a.bcmd == "remove" and i in bm["members"]:
                bm["members"].remove(i)
        board_save(fl, bm)
        print(f"{a.name} members: {bm['members']}")
        running = [i for i in a.ids if i in fl.ids() and run_state(fl, fl.load(i)) == "running"]
        if running:
            print(f"note: {running} are running; membership changes reach them on their next `send`.")
        for i in a.ids:  # keep agent metadata in sync so the next run gets/loses the board dir
            if i in fl.ids():
                m = fl.load(i)
                bs = set(m.get("boards", []))
                (bs.add if a.bcmd == "add" else bs.discard)(a.name)
                m["boards"] = sorted(bs)
                fl.save(m)
    elif a.bcmd == "post":
        bm = board_load(fl, a.name)
        msg = Path(a.msg_file).read_text(encoding="utf-8") if a.msg_file else (a.msg or sys.stdin.read())
        if a.to not in bm["members"] + ["all"]:
            die(f"--to must be a member or 'all' ({bm['members']})")
        ts = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%S")
        topic = re.sub(r"[^a-z0-9]+", "-", (a.subject or "note").lower()).strip("-")[:30] or "note"
        f = board_dir(fl, a.name) / "msgs" / f"{ts}-orchestrator-{topic}.md"
        f.write_text(f"from: orchestrator\nto: {a.to}\nsubject: {a.subject or ''}\n\n{msg.strip()}\n", encoding="utf-8")
        print(f"posted {f.name}")
    elif a.bcmd == "read":
        bm = board_load(fl, a.name)
        cutoff = now() - a.since_minutes * 60 if a.since_minutes else 0
        msgs = [m for m in board_messages(fl, a.name) if m["mtime"] >= cutoff]
        if a.for_id:
            msgs = [m for m in msgs if m["to"] in (a.for_id, "all") or m["from"] == a.for_id]
        print(f"=== board {a.name} [{bm['mode']}] members={bm['members']}  ({len(msgs)} messages)")
        for m in msgs:
            print(f"--- {iso(m['mtime'])} {m['from']} -> {m['to']}: {m['subject']}   [{m['file']}]")
            body = m["body"] if a.full else m["body"][:600] + (" ..." if len(m["body"]) > 600 else "")
            print("    " + body.replace("\n", "\n    "))
    elif a.bcmd == "list":
        bdir = fl.root / "boards"
        for d in sorted(bdir.iterdir()) if bdir.exists() else []:
            if (d / "board.json").exists():
                bm = board_load(fl, d.name)
                print(f"{d.name:<20} {bm['mode']:<10} msgs={len(board_messages(fl, d.name)):<4} members={bm['members']}")
    elif a.bcmd == "notify":
        # Wake finished members that have unread messages addressed to them (or all).
        bm = board_load(fl, a.name)
        for i in bm["members"]:
            if i not in fl.ids():
                continue
            m = fl.load(i)
            st = run_state(fl, m)
            if st == "running" or not m.get("runs"):
                continue
            since = m["runs"][-1]["started"]
            new = [x for x in board_messages(fl, a.name)
                   if x["mtime"] > since and x["from"] != i and x["to"] in (i, "all")]
            if not new:
                continue
            files = "\n".join(f"- {x['path']} (from {x['from']}: {x['subject']})" for x in new)
            text = (f"New messages for you on board `{a.name}`:\n{files}\nRead them, act on anything relevant to "
                    "your task, reply on the board if the protocol asks for it, then give your final report again.")
            if a.dry_run:
                print(f"[dry-run] would notify {i}:\n{text}\n")
            else:
                launch(fl, m, FOLLOWUP.format(id=i, ws=m["workspace"]) + text + "\n", resume=True)
                print(f"notified {i} ({len(new)} new message(s))")


def cmd_path(fl: Fleet, a):
    if a.id:
        meta = fl.load(a.id)
        print(json.dumps({k: meta.get(k) for k in ("workspace", "branch", "base", "conversation_id",
                                                   "model", "committed", "landed")}, indent=2))
        print("logs:", fl.adir(a.id))
    else:
        print(fl.root)


def cmd_console(fl: Fleet, a):
    """open agyconsole (the live Textual console: agents, activity, plans, files, reports, boards; SVG export)
    for this repo in its own window. It only reads .git/agy-fleet, so it is safe at any time."""
    here = Path(__file__).resolve().parent
    if os.name == "nt":
        subprocess.Popen(["cmd", "/c", str(here / "agyconsole.bat"), str(fl.main_root)])
    else:  # a new terminal window (macOS Terminal/iTerm, a Linux terminal emulator, or a tmux window)
        r = subprocess.run(["sh", str(here / "agyconsole.sh"), str(fl.main_root)])
        sys.exit(r.returncode)
    print(f"agyconsole opened for {fl.main_root}")


# ----------------------------------------------------------------------------- CLI
GUARD_VARS = ("AGYFLEET_DELEGATE_ID", "ANTIGRAVITY_CONVERSATION_ID", "ANTIGRAVITY_LS_ADDRESS")


def guard(cmd: str):
    """Delegates must never drive the fleet. agy exports ANTIGRAVITY_* into its agents' shells and the
    runner adds AGYFLEET_DELEGATE_ID, so any invocation from inside a delegate is refused."""
    hit = [v for v in GUARD_VARS if os.environ.get(v)]
    if hit and cmd != "_run":
        print("agyfleet: refusing to run inside a delegate agent environment "
              f"({', '.join(hit)} set). Only the orchestrator may use this tool.", file=sys.stderr)
        sys.exit(77)


def resolve_owner(fl: Fleet, meta: dict, action: str) -> dict:
    if meta.get("shared_owner"):
        die(f"{meta['id']} shares the worktree of {meta['shared_owner']}; run `{action} {meta['shared_owner']}`")
    return meta


def main():
    ap = argparse.ArgumentParser(prog="agyfleet", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("spawn", help="create worktree + launch a Gemini agent in the background")
    s.add_argument("id")
    s.add_argument("--task", help="task text (prefer --task-file for anything long)")
    s.add_argument("--task-file")
    s.add_argument("--model", default=DEFAULT_MODEL, help=f"agy model id (default {DEFAULT_MODEL}; see `agy models`)")
    s.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max"])
    s.add_argument("--base", help="git ref to branch from (default HEAD of main checkout)")
    s.add_argument("--branch-prefix", default="agy/")
    s.add_argument("--worktree-root", help="parent dir for worktrees (default <repo>/../<repo>.agents)")
    s.add_argument("--copy", action="append", default=[], help="untracked file/dir to copy from main checkout "
                                                               "(e.g. .env); repeatable")
    s.add_argument("--setup", help="shell command run in the new worktree before launch (e.g. 'npm ci')")
    s.add_argument("--allow", action="append", default=[], help="extra permission allow rule, e.g. "
                                                                "'command(npm test)'; repeatable")
    s.add_argument("--deny", action="append", default=[])
    s.add_argument("--add-dir", action="append", default=[], help="extra READ dir for the agent workspace")
    s.add_argument("--timeout", type=int, default=1800, help="agy --print-timeout seconds (default 1800)")
    s.add_argument("--stall-timeout", type=int, default=900,
                   help="kill the run if the event stream is silent this long (default 900s; 0=off)")
    s.add_argument("--write-ok", action="append", default=[],
                   help="dir OUTSIDE the worktree the agent may write to (added via --add-dir, allowed by "
                        "validate, told to the agent); repeatable")
    s.add_argument("--board", action="append", default=[], help="message board to join (must be a member)")
    s.add_argument("--share-worktree", metavar="OWNER_ID",
                   help="DISCOURAGED: work in OWNER_ID's worktree/branch instead of a new one")
    s.add_argument("--no-worktree", action="store_true", help="run in --dir (or cwd) without a worktree")
    s.add_argument("--dir")
    s.add_argument("--dangerously-skip-permissions", action="store_true",
                   help="ONLY when the user explicitly asked: agent may run any command unreviewed")

    s = sub.add_parser("status", help="table of agents")
    s.add_argument("ids", nargs="*")
    s.add_argument("-v", "--verbose", action="store_true")

    s = sub.add_parser("log", help="final report + problems (add --steps for a full trace)")
    s.add_argument("id")
    s.add_argument("--all", action="store_true", help="all runs, not just the latest")
    s.add_argument("--steps", action="store_true",
                   help="show the per-step trace (token-heavy; use only to trace an error)")
    s.add_argument("--tail", type=int, default=0, help="with --steps: only the last N steps")
    s.add_argument("--response", action="store_true", help="print the response of every run shown")

    s = sub.add_parser("wait", help="block until agents finish")
    s.add_argument("ids", nargs="*")
    s.add_argument("--timeout", type=int, default=1800)
    s.add_argument("--interval", type=float, default=5)
    s.add_argument("--any", action="store_true", help="return as soon as ANY listed agent stops")

    s = sub.add_parser("send", help="resume the agent's conversation with a follow-up message")
    s.add_argument("id")
    s.add_argument("--msg")
    s.add_argument("--msg-file")
    s.add_argument("--model")
    s.add_argument("--allow", action="append", default=[])

    s = sub.add_parser("diff", help="diff of worktree vs base (incl. untracked)")
    s.add_argument("id")
    s.add_argument("--stat", action="store_true")

    s = sub.add_parser("validate", help="audit the run and optionally run tests; exit 1 on FAIL")
    s.add_argument("id")
    s.add_argument("--test", help="shell command run in the worktree, e.g. 'python -m pytest -q'")
    s.add_argument("--test-timeout", type=int, default=1200)
    s.add_argument("--no-changes-ok", action="store_true", help="research/review tasks: no diff is fine")

    s = sub.add_parser("commit", help="commit all changes in the agent worktree")
    s.add_argument("id")
    s.add_argument("-m", "--message")

    s = sub.add_parser("land", help="merge the agent branch into the main checkout's current branch")
    s.add_argument("id")
    s.add_argument("--strategy", choices=["merge", "squash", "cherry-pick"], default="squash")

    s = sub.add_parser("sync", help="merge main checkout's branch (or --from REF) into the agent branch")
    s.add_argument("id")
    s.add_argument("--from", dest="from_ref")

    s = sub.add_parser("kill", help="stop a running agent (process tree)")
    s.add_argument("id")

    s = sub.add_parser("cleanup", help="remove worktree and branch")
    s.add_argument("id")
    s.add_argument("--keep-branch", action="store_true")
    s.add_argument("--force", action="store_true")
    s.add_argument("--purge", action="store_true", help="also delete logs/metadata")

    s = sub.add_parser("board", help="message boards for inter-agent communication")
    bs = s.add_subparsers(dest="bcmd", required=True)
    b = bs.add_parser("create")
    b.add_argument("name")
    b.add_argument("--members", required=True, help="comma-separated agent ids allowed on this board")
    b.add_argument("--purpose", required=True, help="what the board is for (shown to agents)")
    b.add_argument("--protocol", help="task-specific rules: who reports what, when, to whom")
    b.add_argument("--protocol-file")
    b.add_argument("--mode", choices=sorted(BOARD_MODES), default="open")
    b.add_argument("--max-waits", type=int, default=6, help="max wait-polls an agent may spend on a reply")
    for nm in ("add", "remove"):
        b = bs.add_parser(nm)
        b.add_argument("name")
        b.add_argument("ids", nargs="+")
    b = bs.add_parser("post")
    b.add_argument("name")
    b.add_argument("--to", default="all")
    b.add_argument("--subject")
    b.add_argument("--msg")
    b.add_argument("--msg-file")
    b = bs.add_parser("read")
    b.add_argument("name")
    b.add_argument("--for", dest="for_id")
    b.add_argument("--since-minutes", type=float)
    b.add_argument("--full", action="store_true")
    bs.add_parser("list")
    b = bs.add_parser("notify", help="resume finished members that have unread messages")
    b.add_argument("name")
    b.add_argument("--dry-run", action="store_true")

    s = sub.add_parser("path", help="print state dir, or an agent's workspace/branch/conversation")
    s.add_argument("id", nargs="?")

    sub.add_parser("console", help="open agyconsole, the live console the user watches (new window)")

    s = sub.add_parser("_run")
    s.add_argument("id")
    s.add_argument("n")

    a = ap.parse_args()
    guard(a.cmd)
    fl = Fleet()
    {"spawn": cmd_spawn, "status": cmd_status, "log": cmd_log, "wait": cmd_wait, "send": cmd_send,
     "diff": cmd_diff, "validate": cmd_validate, "commit": cmd_commit, "land": cmd_land, "kill": cmd_kill,
     "cleanup": cmd_cleanup, "path": cmd_path, "board": cmd_board, "sync": cmd_sync, "console": cmd_console, "_run": cmd__run}[a.cmd](fl, a)


if __name__ == "__main__":
    main()
