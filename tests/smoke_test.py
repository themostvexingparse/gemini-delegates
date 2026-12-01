"""End-to-end smoke test of agyfleet with a stub `agy` (tests/fake_agy.py). Runs on Linux, macOS and Windows.

    python tests/smoke_test.py

Covers: spawn in a worktree -> wait -> status -> validate -> commit -> land -> cleanup; the stall watchdog; kill;
the delegate guard; and (macOS/Linux) the agyfleet.sh / agyconsole.sh launchers.
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FLEET = ROOT / "agyfleet.py"
WIN = os.name == "nt"
failures: list[str] = []


def check(cond: bool, what: str, detail: str = ""):
    print(("  ok    " if cond else "  FAIL  ") + what)
    if not cond:
        failures.append(what)
        if detail:
            print("        " + detail.strip().replace("\n", "\n        "))


def run(args, cwd, env, mode="ok", timeout=120):
    e = dict(env, FAKE_AGY_MODE=mode)
    return subprocess.run(args, cwd=cwd, env=e, capture_output=True, text=True, timeout=timeout)


def fleet(*args, cwd, env, mode="ok", timeout=120):
    return run([sys.executable, str(FLEET), *args], cwd, env, mode, timeout)


def alive(pid: int) -> bool:
    if WIN:
        return str(pid) in subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                                          capture_output=True, text=True).stdout
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def meta(repo: Path, aid: str) -> dict:
    return json.loads((repo / ".git" / "agy-fleet" / "agents" / aid / "meta.json").read_text(encoding="utf-8"))


def main():
    tmp = Path(tempfile.mkdtemp(prefix="agyfleet-smoke-"))
    try:
        # a stub `agy` first on PATH, and none of the guard variables set
        bin_ = tmp / "bin"
        bin_.mkdir()
        stub = ROOT / "tests" / "fake_agy.py"
        if WIN:
            (bin_ / "agy.cmd").write_text(f'@"{sys.executable}" "{stub}" %*\r\n')
        else:
            p = bin_ / "agy"
            p.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{stub}" "$@"\n')
            p.chmod(p.stat().st_mode | stat.S_IEXEC)
        env = {k: v for k, v in os.environ.items()
               if k not in ("AGYFLEET_DELEGATE_ID", "ANTIGRAVITY_CONVERSATION_ID", "ANTIGRAVITY_LS_ADDRESS")}
        env["PATH"] = str(bin_) + os.pathsep + env["PATH"]
        env["HOME"] = env["USERPROFILE"] = str(tmp / "home")   # no real agy settings involved

        repo = tmp / "proj"
        repo.mkdir()
        for g in (["init", "-q", "-b", "main"], ["config", "user.email", "t@example.com"],
                  ["config", "user.name", "t"]):
            subprocess.run(["git", *g], cwd=repo, check=True)
        (repo / "README.md").write_text("proj\n")
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)

        print("lifecycle")
        r = fleet("spawn", "hello", "--task", "Write hello.txt", cwd=repo, env=env)
        check(r.returncode == 0, "spawn", r.stderr + r.stdout)
        r = fleet("wait", "hello", "--timeout", "60", "--interval", "1", cwd=repo, env=env)
        check(r.returncode == 0 and "done" in r.stdout, "wait -> done", r.stdout + r.stderr)
        r = fleet("validate", "hello", cwd=repo, env=env)
        check(r.returncode == 0, "validate -> PASS", r.stdout + r.stderr)
        r = fleet("commit", "hello", cwd=repo, env=env)
        check(r.returncode == 0, "commit", r.stdout + r.stderr)
        r = fleet("land", "hello", cwd=repo, env=env)
        check(r.returncode == 0 and (repo / "hello.txt").exists(), "land -> hello.txt on main", r.stdout + r.stderr)
        r = fleet("cleanup", "hello", cwd=repo, env=env)
        check(r.returncode == 0, "cleanup", r.stdout + r.stderr)

        print("stall watchdog")
        r = fleet("spawn", "hang", "--task", "hang", "--stall-timeout", "4", cwd=repo, env=env, mode="hang")
        check(r.returncode == 0, "spawn (hanging agent)", r.stderr)
        r = fleet("wait", "hang", "--timeout", "90", "--interval", "1", cwd=repo, env=env)
        check("stalled" in r.stdout, "wait -> stalled", r.stdout + r.stderr)
        m = meta(repo, "hang")
        ex = repo / ".git" / "agy-fleet" / "agents" / "hang" / "run1.exit.json"
        check(ex.exists() and json.loads(ex.read_text()).get("stalled"), "exit record says stalled")
        time.sleep(1)
        check(not alive(m["runs"][-1]["agy_pid"]), "agy process is gone after the watchdog")
        fleet("cleanup", "hang", "--force", "--purge", cwd=repo, env=env)

        print("kill")
        r = fleet("spawn", "victim", "--task", "hang", "--stall-timeout", "600", cwd=repo, env=env, mode="hang")
        check(r.returncode == 0, "spawn (agent to kill)", r.stderr)
        for _ in range(50):
            m = meta(repo, "victim")
            if m["runs"][-1].get("agy_pid"):
                break
            time.sleep(0.2)
        pids = [m["runs"][-1].get("agy_pid"), m["runs"][-1].get("runner_pid")]
        r = fleet("kill", "victim", cwd=repo, env=env)
        check(r.returncode == 0, "kill", r.stdout + r.stderr)
        time.sleep(2)
        check(all(p and not alive(p) for p in pids), "agy and runner processes are gone", str(pids))
        r = fleet("status", "victim", cwd=repo, env=env)
        check("killed" in r.stdout, "status -> killed", r.stdout)
        fleet("cleanup", "victim", "--force", "--purge", cwd=repo, env=env)

        print("guard")
        r = fleet("status", cwd=repo, env=dict(env, AGYFLEET_DELEGATE_ID="x"))
        check(r.returncode == 77, "refuses to run inside a delegate", r.stderr)

        if not WIN:
            print("shell launchers")
            r = run(["sh", str(ROOT / "agyfleet.sh"), "status"], repo, env)
            check(r.returncode == 0, "agyfleet.sh status", r.stdout + r.stderr)
            r = run(["sh", str(ROOT / "agyfleet.sh"), "path"], repo, env)
            check(r.returncode == 0 and "agy-fleet" in r.stdout, "agyfleet.sh path", r.stdout + r.stderr)
            headless = {k: v for k, v in env.items() if k not in ("DISPLAY", "WAYLAND_DISPLAY", "TMUX")}
            if sys.platform != "darwin":
                r = run(["sh", str(ROOT / "agyconsole.sh"), str(repo)], repo, headless)
                ok = r.returncode == 0 and "agyconsole.py" in r.stdout
                if "needs Python" in r.stderr:
                    ok = r.returncode == 1          # textual not installed: a clear message is the right outcome
                check(ok, "agyconsole.sh without a display prints the command", r.stdout + r.stderr)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print("\n" + ("ALL PASSED" if not failures else f"{len(failures)} FAILED: " + "; ".join(failures)))
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
