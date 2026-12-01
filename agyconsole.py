"""agyconsole: a live, scrollable, colour-coded console for agyfleet Gemini delegate agents (any repo).

    python agyconsole.py [REPO]            (default: the current directory)
    agyconsole.bat [REPO]                  (Windows: opens it in its own console window)

It reads only the files agyfleet already writes (<repo>/.git/agy-fleet/ or <repo>/.agy-fleet/), never the agents
themselves, so it is safe to open, close and reopen at any time.

Layout:
  top     one row per agent: state, run, elapsed, steps, tool calls, files written, errors, denials, tokens, current
          action, task. Running agents first; finished agents of the last 24 h below (key `a` shows all).
  bottom  tabs for the selected agent (all scrollable):
            Activity  every step: tool, its main argument (command, file, query), duration, errors
            Plan      the agent's own step plan (update_steps), with status
            Files     files the agent wrote, plus `git status` / `git diff --stat` of its worktree vs its base
            Report    the final report (result.response), rendered as Markdown
            Board     messages on the agent's message boards
            Task      the prompt it was given
Keys: up/down select agent, 1-6 switch tab, f toggle follow (auto-scroll), a all/recent agents, r refresh,
      s save the screen as SVG (<fleet>/screenshots/), q quit.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from rich.markdown import Markdown as RichMarkdown
from rich.table import Table
from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.widgets import DataTable, Footer, Header, RichLog, Static, TabbedContent, TabPane

STATE_STYLE = {"running": "bold green", "done": "cyan", "failed": "bold red", "stalled": "bold yellow",
               "denied": "bold magenta", "killed": "red", "starting": "yellow", "unknown": "dim"}
TOOL_ICON = {"run_command": "$", "read_file": "R", "view_file": "R", "write_file": "W", "edit_file": "E",
             "replace_file_content": "E", "multi_replace_file_content": "E", "grep_search": "?", "list_dir": "L",
             "search_web": "@", "read_url_content": "@", "update_steps": "#", "wait": "~", "browser_subagent": "B"}
MAIN_ARG = ("CommandLine", "command", "TargetFile", "Path", "path", "AbsolutePath", "file_path", "Query", "query",
            "SearchPath", "DirectoryPath", "Url", "url", "Task")


def fleet_root(repo: Path) -> Path | None:
    for c in (repo / ".git" / "agy-fleet", repo / ".agy-fleet"):
        if c.is_dir():
            return c
    return None


def fmt_dur(s: float | None) -> str:
    if s is None:
        return "-"
    s = int(s)
    return f"{s // 3600}h{s % 3600 // 60:02d}m" if s >= 3600 else f"{s // 60}m{s % 60:02d}s"


def short(v, n=110) -> str:
    s = str(v).replace("\r", " ").replace("\n", " ⏎ ")
    return s if len(s) <= n else s[: n - 1] + "…"


@dataclass
class Event:
    t: float
    kind: str          # tool | response | user | system | result | error
    state: str
    tool: str = ""
    arg: str = ""
    dur: float | None = None
    error: str = ""
    tokens: int = 0
    index: int = -1


@dataclass
class Agent:
    id: str
    dir: Path
    meta: dict = field(default_factory=dict)
    run: int = 0
    events: list[Event] = field(default_factory=list)
    offset: int = 0
    plan: list[dict] = field(default_factory=list)
    written: dict[str, int] = field(default_factory=dict)
    result: dict | None = None
    exit: dict | None = None
    tokens_out: int = 0
    tool_calls: int = 0
    errors: int = 0
    last_mtime: float = 0.0
    active: dict[int, Event] = field(default_factory=dict)

    @property
    def started(self) -> float:
        runs = self.meta.get("runs") or []
        return float(runs[-1].get("started", self.meta.get("created", 0))) if runs else float(self.meta.get("created", 0))

    @property
    def denied(self) -> int:
        return len((self.result or {}).get("denied_actions") or [])

    @property
    def state(self) -> str:
        if self.exit is not None:
            if self.denied:
                return "denied"
            st = str((self.result or {}).get("status", "")).upper()
            if self.exit.get("killed") or self.exit.get("stalled"):
                return "stalled" if self.exit.get("stalled") else "killed"
            return "done" if (self.exit.get("code") == 0 and st in ("SUCCESS", "")) else "failed"
        if not self.events:
            return "starting"
        stall = float(self.meta.get("stall_timeout") or 900)
        return "running" if time.time() - self.last_mtime < stall else "stalled"

    @property
    def elapsed(self) -> float:
        end = float(self.exit.get("ended")) if (self.exit and self.exit.get("ended")) else time.time()
        return max(0.0, end - self.started)

    @property
    def current(self) -> str:
        if self.exit is not None:
            return "finished"
        if self.active:
            e = self.active[max(self.active)]
            return f"{e.tool} {short(e.arg, 60)}"
        return self.events[-1].kind if self.events else "-"

    # ------------------------------------------------------------------ incremental NDJSON parsing
    def load(self) -> bool:
        changed = False
        try:
            meta = json.loads((self.dir / "meta.json").read_text(encoding="utf-8"))
        except Exception:
            return False
        runs = meta.get("runs") or []
        run = int(runs[-1]["n"]) if runs else 1
        if run != self.run:                                    # a new run (send): start over for that run
            self.run, self.events, self.offset, self.plan, self.result, self.exit = run, [], 0, [], None, None
            self.tokens_out = self.tool_calls = self.errors = 0
            self.active = {}
            changed = True
        self.meta = meta
        nd = self.dir / f"run{self.run}.ndjson"
        if nd.exists():
            st = nd.stat()
            self.last_mtime = st.st_mtime
            if st.st_size > self.offset:
                with open(nd, "rb") as fh:
                    fh.seek(self.offset)
                    chunk = fh.read()
                cut = chunk.rfind(b"\n") + 1
                self.offset += cut
                for line in chunk[:cut].splitlines():
                    self._event(line)
                changed = True
        ex = self.dir / f"run{self.run}.exit.json"
        if self.exit is None and ex.exists():
            try:
                self.exit = json.loads(ex.read_text(encoding="utf-8"))
                changed = True
            except Exception:
                pass
        return changed

    def _event(self, line: bytes):
        try:
            e = json.loads(line)
        except Exception:
            return
        now = time.time()
        if e.get("event") == "result":
            r = e.get("result") if isinstance(e.get("result"), dict) else e
            self.result = r
            self.events.append(Event(now, "result", str(r.get("status", "")), arg=short(r.get("response", ""), 140)))
            return
        su = e.get("step_update")
        if not su:
            return
        st, typ, idx = su.get("state", ""), su.get("step_type", ""), int(su.get("step_index", -1))
        dur = su.get("duration_seconds")
        usage = su.get("usage") or {}
        if typ == "tool":
            info = su.get("tool_info") or {}
            name = su.get("tool_name") or info.get("name", "?")
            params = info.get("parameters") or {}
            arg = next((params[k] for k in MAIN_ARG if k in params and params[k]), "")
            if name == "update_steps":
                self.plan = params.get("steps") or self.plan
                arg = " | ".join(f"{s.get('status', '?')[:4]}:{s.get('title', '')}" for s in self.plan)
            ev = Event(now, "tool", st, tool=name, arg=short(arg, 400), dur=dur, index=idx)
            if st == "ACTIVE":
                self.active[idx] = ev
                self.tool_calls += 1
            else:
                self.active.pop(idx, None)
                if name in ("write_file", "edit_file", "replace_file_content", "multi_replace_file_content") and st == "DONE":
                    p = str(params.get("TargetFile") or params.get("Path") or params.get("path") or params.get("file_path") or arg)
                    self.written[p] = self.written.get(p, 0) + 1
                if st == "ERROR":
                    self.errors += 1
                    err = info.get("error") or {}
                    ev.error = short(err.get("message", err) if isinstance(err, dict) else err, 300)
            self.events.append(ev)
        elif typ == "agent_response":
            if st == "DONE":
                out = int(usage.get("output_tokens") or 0)
                self.tokens_out += out
                self.events.append(Event(now, "response", st, dur=dur, tokens=out, index=idx,
                                         arg=f"thought {int(usage.get('thinking_tokens') or 0)} tok, wrote {out} tok"))
        elif typ in ("user_input", "system_message") and st == "DONE":
            self.events.append(Event(now, "user" if typ == "user_input" else "system", st, index=idx,
                                     arg="task delivered" if typ == "user_input" else "system message"))


def render_event(e: Event) -> Text:
    tm = time.strftime("%H:%M:%S", time.localtime(e.t))
    t = Text(f"{tm} ", style="dim")
    if e.kind == "tool":
        icon = TOOL_ICON.get(e.tool, "•")
        if e.state == "ACTIVE":
            t.append(f"{icon} ", style="bold yellow"); t.append(f"{e.tool:<22}", style="yellow"); t.append(e.arg)
        elif e.state == "ERROR":
            t.append(f"{icon} ", style="bold red"); t.append(f"{e.tool:<22}", style="red")
            t.append(e.arg + "  "); t.append(f"✗ {e.error}", style="bold red")
        else:
            style = "bold blue" if e.tool == "update_steps" else ("green" if e.tool in ("write_file", "edit_file",
                    "replace_file_content", "multi_replace_file_content") else "white")
            t.append(f"{icon} ", style=f"bold {style.split()[-1]}"); t.append(f"{e.tool:<22}", style=style)
            t.append(e.arg); t.append(f"  ✓ {fmt_dur(e.dur) if e.dur and e.dur >= 1 else ''}", style="dim green")
    elif e.kind == "response":
        t.append("◆ agent step              ", style="magenta"); t.append(e.arg, style="magenta")
    elif e.kind == "result":
        t.append("■ RESULT ", style="bold reverse cyan"); t.append(f" {e.state}  ", style="bold cyan"); t.append(e.arg)
    else:
        t.append(f"· {e.arg}", style="dim")
    return t


class AgentConsole(App):
    CSS = """
    #agents { height: 14; border: round $accent; }
    TabbedContent { height: 1fr; }
    RichLog { border: none; }
    .pad { padding: 0 1; }
    """
    TITLE = "agyconsole"
    BINDINGS = [Binding("q", "quit", "quit"), Binding("r", "refresh_now", "refresh"),
                Binding("f", "toggle_follow", "follow"), Binding("a", "toggle_all", "all/recent"),
                Binding("1", "tab('activity')", "activity"), Binding("2", "tab('plan')", "plan"),
                Binding("3", "tab('files')", "files"), Binding("4", "tab('report')", "report"),
                Binding("5", "tab('board')", "board"), Binding("6", "tab('task')", "task"),
                Binding("s", "save_svg", "save SVG")]

    def __init__(self, repo: Path):
        super().__init__()
        self.repo, self.root = repo, fleet_root(repo)
        self.agents: dict[str, Agent] = {}
        self.selected: str | None = None
        self.follow, self.show_all = True, False
        self.shown_events = 0
        self._files_cache: dict[str, tuple[float, str]] = {}
        self.sub_title = str(repo)

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        yield DataTable(id="agents", cursor_type="row", zebra_stripes=True)
        with TabbedContent(initial="activity"):
            with TabPane("Activity", id="activity"):
                yield RichLog(id="log", wrap=True, markup=False, highlight=False, max_lines=20000, auto_scroll=True)
            with TabPane("Plan", id="plan"):
                yield VerticalScroll(Static(id="plan_v", classes="pad"))
            with TabPane("Files", id="files"):
                yield VerticalScroll(Static(id="files_v", classes="pad"))
            with TabPane("Report", id="report"):
                yield VerticalScroll(Static(id="report_v", classes="pad"))
            with TabPane("Board", id="board"):
                yield VerticalScroll(Static(id="board_v", classes="pad"))
            with TabPane("Task", id="task"):
                yield VerticalScroll(Static(id="task_v", classes="pad"))
        yield Footer()

    def on_mount(self):
        t = self.query_one("#agents", DataTable)
        for c in ("Agent", "State", "Run", "Elapsed", "Steps", "Tools", "Writes", "Errors", "Denied", "Tok out",
                  "Now", "Task"):
            t.add_column(c, key=c)
        if self.root is None:
            self.query_one("#log", RichLog).write(Text(f"No agyfleet state under {self.repo} (.git/agy-fleet or .agy-fleet).",
                                                         style="bold red"))
            return
        self.refresh_all()
        self.set_interval(2.0, self.refresh_all)
        self.set_interval(15.0, self.refresh_static)

    # ------------------------------------------------------------------ data
    def scan(self) -> bool:
        changed = False
        for d in sorted((self.root / "agents").glob("*")):
            if (d / "meta.json").exists():
                a = self.agents.setdefault(d.name, Agent(d.name, d))
                changed |= a.load()
        return changed

    def visible(self) -> list[Agent]:
        order = {"running": 0, "starting": 0, "stalled": 1, "denied": 1, "failed": 2, "killed": 2, "done": 3}
        ags = [a for a in self.agents.values()
               if self.show_all or a.state in ("running", "starting", "stalled") or time.time() - a.started < 86400]
        return sorted(ags, key=lambda a: (order.get(a.state, 4), -a.started))

    # ------------------------------------------------------------------ refresh
    def refresh_all(self):
        self.scan()
        t = self.query_one("#agents", DataTable)
        ags = self.visible()
        keys = [a.id for a in ags]
        rows = {a.id: self.row(a) for a in ags}
        current_keys = [str(k.value) for k in t.rows]
        if current_keys != keys:
            sel = self.selected
            t.clear()
            for k in keys:
                t.add_row(*rows[k], key=k)
            if sel in keys:
                t.move_cursor(row=keys.index(sel))
        else:
            for k in keys:
                for col, val in zip(t.columns, rows[k]):
                    t.update_cell(k, col, val)
        if self.selected is None and keys:
            self.selected = keys[0]
        n_run = sum(a.state == "running" for a in self.agents.values())
        self.title = f"agyconsole · {n_run} running · {len(ags)} shown / {len(self.agents)} agents"
        self.refresh_log()

    def row(self, a: Agent):
        st = a.state
        return (Text(a.id, style="bold"), Text(st, style=STATE_STYLE.get(st, "")), str(a.run), fmt_dur(a.elapsed),
                str(len(a.events)), str(a.tool_calls), Text(str(len(a.written)), style="green" if a.written else "dim"),
                Text(str(a.errors), style="red" if a.errors else "dim"), Text(str(a.denied), style="magenta" if a.denied else "dim"),
                f"{a.tokens_out:,}", short(a.current, 48), short(a.meta.get("task_head", "").lstrip("# "), 70))

    def refresh_log(self, reset=False):
        a = self.agents.get(self.selected or "")
        log = self.query_one("#log", RichLog)
        if a is None:
            return
        if reset or self.shown_events > len(a.events):
            log.clear(); self.shown_events = 0
            log.write(Text(f"── {a.id} · run {a.run} · {a.meta.get('model', '')} · {a.meta.get('workspace', '')}",
                           style="bold reverse"))
        for e in a.events[self.shown_events:]:
            log.write(render_event(e), scroll_end=self.follow)
        self.shown_events = len(a.events)
        if reset:
            self.refresh_static()

    def refresh_static(self):
        a = self.agents.get(self.selected or "")
        if a is None:
            return
        # Plan
        if a.plan:
            pt = Table(box=None, show_header=True, header_style="bold")
            pt.add_column("#", justify="right"); pt.add_column("status"); pt.add_column("step")
            colour = {"completed": "green", "done": "green", "in_progress": "bold yellow", "pending": "dim", "blocked": "red"}
            for i, s in enumerate(a.plan, 1):
                stt = str(s.get("status", "?"))
                pt.add_row(str(i), Text(stt, style=colour.get(stt, "")), str(s.get("title", "")))
            self.query_one("#plan_v", Static).update(pt)
        else:
            self.query_one("#plan_v", Static).update(Text("(no plan posted yet)", style="dim"))
        # Files
        self.query_one("#files_v", Static).update(self.files_view(a))
        # Report
        rep = (a.result or {}).get("response") if a.result else None
        self.query_one("#report_v", Static).update(RichMarkdown(rep) if rep else Text(
            "(no final report yet: the agent is still running)" if a.exit is None else "(no report)", style="dim"))
        # Board
        self.query_one("#board_v", Static).update(self.board_view(a))
        # Task
        p = a.dir / f"run{a.run}.prompt.txt"
        txt = p.read_text(encoding="utf-8", errors="replace") if p.exists() else ""
        marker = txt.rfind("# Task")
        self.query_one("#task_v", Static).update(RichMarkdown(txt[marker:] if marker >= 0 else txt))

    def files_view(self, a: Agent):
        t = Table(title="files written by the agent (file tools)", box=None, header_style="bold")
        t.add_column("writes", justify="right"); t.add_column("path")
        for p, n in sorted(a.written.items()):
            t.add_row(str(n), Text(p, style="green"))
        ws, base = a.meta.get("workspace"), a.meta.get("base")
        cached = self._files_cache.get(a.id)
        if ws and (cached is None or time.time() - cached[0] > 15):
            try:
                git = lambda *args: subprocess.run(["git", "-C", ws, *args], capture_output=True, text=True,  # noqa: E731
                                                   encoding="utf-8", errors="replace", timeout=20).stdout
                txt = "git status --short:\n" + (git("status", "--short") or "(clean)\n")
                if base:
                    txt += f"\ngit diff --stat {base[:10]}:\n" + (git("diff", "--stat", base) or "(no tracked changes)\n")
            except Exception as ex:
                txt = f"(git unavailable: {ex})"
            self._files_cache[a.id] = cached = (time.time(), txt)
        from rich.console import Group
        return Group(t, Text(""), Text(cached[1] if cached else "", style="white"))

    def board_view(self, a: Agent):
        boards = a.meta.get("boards") or []
        if not boards:
            return Text("(this agent is on no message board)", style="dim")
        from rich.console import Group
        from rich.panel import Panel
        parts = []
        for b in boards:
            msgs = sorted((self.root / "boards" / b / "msgs").glob("*.md"))
            parts.append(Text(f"board {b}: {len(msgs)} messages", style="bold"))
            for m in msgs[-40:]:
                body = m.read_text(encoding="utf-8", errors="replace")
                head, _, rest = body.partition("\n\n")
                frm = next((l.split(":", 1)[1].strip() for l in head.splitlines() if l.startswith("from:")), "?")
                subj = next((l.split(":", 1)[1].strip() for l in head.splitlines() if l.startswith("subject:")), m.name)
                style = "cyan" if frm == "orchestrator" else ("green" if frm == a.id else "yellow")
                parts.append(Panel(RichMarkdown(rest[:4000]), title=f"{frm} → {subj}", border_style=style, title_align="left"))
        return Group(*parts)

    # ------------------------------------------------------------------ events
    def on_data_table_row_highlighted(self, ev: DataTable.RowHighlighted):
        key = str(ev.row_key.value) if ev.row_key is not None else None
        if key and key != self.selected:
            self.selected = key
            self.refresh_log(reset=True)

    def action_save_svg(self):
        """write the current screen as an SVG image to <fleet>/screenshots/ (also: Ctrl+P > Save screenshot)."""
        d = (self.root or self.repo) / "screenshots"
        d.mkdir(parents=True, exist_ok=True)
        path = self.save_screenshot(filename=f"agyconsole_{time.strftime('%Y%m%d_%H%M%S')}.svg", path=str(d))
        self.notify(f"saved {path}")

    def action_refresh_now(self):
        self._files_cache.clear(); self.refresh_all(); self.refresh_static()

    def action_toggle_follow(self):
        self.follow = not self.follow
        self.notify(f"follow {'on' if self.follow else 'off'}")

    def action_toggle_all(self):
        self.show_all = not self.show_all
        self.refresh_all()

    def action_tab(self, tab: str):
        self.query_one(TabbedContent).active = tab


if __name__ == "__main__":
    repo = Path(sys.argv[1] if len(sys.argv) > 1 else os.getcwd()).resolve()
    AgentConsole(repo).run()
