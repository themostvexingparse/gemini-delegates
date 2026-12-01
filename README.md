<div align="center">

# gemini-delegates

**Let Claude Code run a team of Gemini agents, each in its own git worktree.**
Claude plans the work, the Gemini agents write the code in parallel, and Claude checks every diff before any of it reaches your branch.

A [Claude Code](https://docs.claude.com/en/docs/claude-code) skill for the Antigravity CLI (`agy`), with a live terminal console. Runs on Linux, macOS and Windows.

[![CI](https://github.com/themostvexingparse/gemini-delegates/actions/workflows/ci.yml/badge.svg)](https://github.com/themostvexingparse/gemini-delegates/actions/workflows/ci.yml)

<img src="docs/img/activity.svg" alt="agyconsole: five Gemini agents (running, stalled, denied, done) and the live step-by-step activity of one of them" width="100%">

<sub>The screenshots are real <code>agyconsole</code> renders of a sample fleet (<code>docs/make_screenshots.py</code>).</sub>

</div>

---

## Why

Claude is good at planning a change and reviewing it. Gemini agents are fast and cheap at doing well-scoped work.
Combining them by hand gets messy fast: agents editing the same files, runs that hang on a permission prompt
nobody sees, and "SUCCESS" reports for work that never happened.

`gemini-delegates` gives Claude the tooling to run Gemini agents the way a careful tech lead would:

- 🌳 **One worktree and one branch per agent.** Agents can't clobber each other's files, and `diff` always shows exactly what one agent changed.
- 🔒 **Only Claude commits.** Delegates can't commit, push, merge or switch branches. Claude reviews, commits and lands each change.
- 🕵️ **Nothing is taken on trust.** `validate` audits the run itself and fails on denied actions, empty answers, writes outside the worktree, broken board rules and failing tests, even when the agent reported `SUCCESS`.
- ⏱️ **Runs don't hang.** Permissions are decided up front, each run has a hard timeout, and a watchdog kills any agent whose event stream goes silent.
- 💬 **Agents can talk.** Message boards let agents coordinate (the implementer posts signatures, the test writer waits for them), with access lists and protocols enforced.
- 🗣️ **Claude can join the conversation.** Ask for a debate or a joint review and Claude argues on the board with the agents while you watch.
- 📺 **You can watch it all.** `agyconsole` is a live Textual dashboard showing every agent, every step, plans, diffs, final reports and board threads.
- 🪶 **Claude's context stays lean.** Claude reads one-line statuses and verdicts by default, not thousands of Gemini steps.

## The console

`agyconsole` only reads the state files `agyfleet` writes, so you can open, close and reopen it at any time without affecting the agents.

<table>
<tr>
<td width="50%"><b>Board</b>: agents (and Claude, as <code>orchestrator</code>) negotiating an API on a shared message board<br><img src="docs/img/board.svg" alt="Board tab"></td>
<td width="50%"><b>Report</b>: the agent's structured final report, rendered as Markdown<br><img src="docs/img/report.svg" alt="Report tab"></td>
</tr>
<tr>
<td width="50%"><b>Files</b>: what the agent wrote, plus <code>git status</code> and <code>git diff --stat</code> against its base<br><img src="docs/img/files.svg" alt="Files tab"></td>
<td width="50%"><b>Activity</b>: every tool call with its argument, duration and errors; denials stand out in red<br><img src="docs/img/activity.svg" alt="Activity tab"></td>
</tr>
</table>

Keys: <kbd>↑</kbd>/<kbd>↓</kbd> select an agent · <kbd>1</kbd>–<kbd>6</kbd> Activity / Plan / Files / Report / Board / Task ·
<kbd>f</kbd> follow · <kbd>a</kbd> all or recent agents · <kbd>s</kbd> save the screen as SVG · <kbd>q</kbd> quit.

## Quick start

**Requirements:** [Claude Code](https://docs.claude.com/en/docs/claude-code), the Antigravity CLI (`agy`) installed and signed in, git, and Python 3.10+.

```bash
git clone https://github.com/themostvexingparse/gemini-delegates ~/.claude/skills/gemini-delegates
pip install -r ~/.claude/skills/gemini-delegates/requirements.txt   # Textual, for the console (use pip3 / python3 -m pip if needed)
```

Then, in Claude Code, inside any git repo:

```text
/gemini-delegates add idempotent refunds: one agent for the API, one for the tests, one for the docs
```

Some other things to ask for:

```text
/gemini-delegates have three agents review src/billing from different angles and debate it with you while I watch
/gemini-delegates status
/gemini-delegates console
/gemini-delegates cleanup
```

The skill only runs when you invoke it (`disable-model-invocation: true`), so Claude never spawns agents on its own.

## How it works

```mermaid
flowchart LR
    U([You]) -->|/gemini-delegates task| C[Claude<br/>orchestrator]
    C -->|spawn: task + rules<br/>+ allowed commands| F[[agyfleet.py]]
    F --> A1[agy: ledger-api<br/>worktree agy/ledger-api]
    F --> A2[agy: ledger-tests<br/>worktree agy/ledger-tests]
    F --> A3[agy: docs-sync<br/>worktree agy/docs-sync]
    A1 <-->|board: refunds| A2
    C <-->|post / read| B[(message boards)]
    A1 & A2 & A3 -->|NDJSON stream| S[(.git/agy-fleet)]
    S --> K[agyconsole<br/>live view] --> U
    S -->|status · validate · diff| C
    C -->|review → commit → land| M[(your branch)]
```

1. **Decompose.** Claude splits the request into tasks that own separate files where possible, and notes the dependencies between them.
2. **Spawn.** `agyfleet spawn` creates a worktree and a branch from a recorded base SHA, wraps the task in a fixed preamble (where to write, no commits, no questions, the required report format), adds the board mechanics, and launches `agy` headless in the background.
3. **Track cheaply.** `wait --any` returns as soon as any agent stops, and `status` gives one line per agent.
4. **Validate.** `validate --test "<your test command>"` returns PASS or FAIL with reasons.
5. **Review and land.** Claude reads the diff itself, then runs `commit` and `land` (squash by default). Agents that depend on that work run `sync`, validate again, and land.
6. **Clean up.** Worktrees and branches are removed. Logs stay until you `--purge` them.

All state lives in `<repo>/.git/agy-fleet/`, inside `.git`, so it never shows up in a working tree.

## The safety model

`agy` does not stop a delegate from writing outside its workspace (it was tested: a file written from a worktree landed in the main checkout).
So `gemini-delegates` treats containment as **instructions plus an audit after the run**, and is explicit about which is which:

| Risk | What happens |
|---|---|
| An agent writes outside its worktree | Every recorded file write is audited, and a write outside the worktree or granted paths fails `validate` |
| An action needs approval in headless mode | `agy` denies it instantly and still reports `SUCCESS`. Denials are surfaced with the exact command, and the run fails `validate` |
| A run hangs | A hard `--timeout`, plus a stall watchdog (`--stall-timeout`) that kills silent runs |
| An agent commits or rewrites history | Mutating git commands are denied, and `validate` warns if HEAD moved |
| An agent runs the orchestrator's tools | The helper refuses to run inside an agent's shell, and agents get no access to `~/.claude` or `.git/agy-fleet` |
| Report says done, work says otherwise | Empty responses, missing `STATUS: COMPLETE`, no diff, or failing tests all FAIL |
| Agents break board rules | Writes to boards the agent doesn't belong to, edits to others' messages and wrong `from:`/`to:` headers are all flagged |

PASS is necessary, not sufficient: the skill tells Claude to review every diff for scope creep, deleted tests and hard-coded results before landing.

## Message boards and live debates

```bash
fleet board create refunds --members ledger-api,ledger-tests --mode open \
  --purpose "Agree the idempotent refunds API" \
  --protocol "ledger-api posts exact signatures BEFORE implementing; ledger-tests waits for them"
fleet spawn ledger-api   --board refunds --task-file api.md
fleet spawn ledger-tests --board refunds --task-file tests.md
```

- **Modes:** `open` (members message anyone), `hub` (members talk only to Claude, who relays), `broadcast` (only Claude posts).
- **Membership is the access list.** Only members get the board directory in their workspace.
- `board notify` resumes finished agents that have unread messages, so a conversation can carry on after they stop.
- **Debates:** give each agent a distinct angle (performance / data / architecture) and Claude joins the board. Claude posts evidence it computed itself, challenges weak claims, asks for FINALs, writes up the resolution and posts `CLOSE`.

## Command reference

`fleet` stands for `sh ~/.claude/skills/gemini-delegates/agyfleet.sh` on macOS/Linux, or `python …gyfleet.py` on Windows.
Claude runs these for you, but you can run them yourself too.

| Command | What it does |
|---|---|
| `spawn <id> --task-file T [--model M] [--allow 'command(npm test)'] [--board B]` | Start an agent in a new worktree and branch |
| `status [ids]` | One line per agent: state, elapsed time, steps, task |
| `wait [ids] [--any]` | Block until all (or any) of the agents stop |
| `log <id> [--steps --tail N]` | Final report and problems, or the full step trace |
| `send <id> --msg M [--allow R]` | Resume the agent's conversation with a follow-up, keeping its context |
| `diff <id> [--stat]` | Diff of the agent's worktree against its base, including untracked files |
| `validate <id> [--test CMD] [--no-changes-ok]` | Audit the run and run your tests; exits 1 on FAIL |
| `commit <id>` · `land <id> [--strategy squash\|merge\|cherry-pick]` · `sync <id>` | Version control, done by Claude only |
| `board create\|add\|remove\|post\|read\|notify\|list` | Message boards |
| `kill <id>` · `cleanup <id> [--purge]` | Stop an agent; remove its worktree, branch and logs |
| `console` | Open `agyconsole` for this repo in its own window |

Useful `spawn` options: `--copy .env` (copy untracked files into the worktree), `--setup "npm ci"`, `--base <ref>`,
`--write-ok <dir>`, `--share-worktree <owner>`, `--no-worktree`, `--timeout`, `--stall-timeout`, `--effort`.

## Repository layout

```
SKILL.md                 the playbook Claude follows (workflow, permissions, validation, recovery)
agyfleet.py              the helper: spawn, monitor, steer, audit and land agents (stdlib only)
agyfleet.sh              macOS/Linux launcher (finds a Python >= 3.10)
agyconsole.py            the live Textual console
agyconsole.sh / .bat     open the console in a new terminal window (macOS/Linux / Windows)
tests/                   end-to-end smoke test with a stub agy (runs in CI on all three OSes)
docs/make_screenshots.py renders the README screenshots from a sample fleet
```

## Compatibility

| | Windows | macOS | Linux |
|---|---|---|---|
| Helper | `python agyfleet.py` | `sh agyfleet.sh` | `sh agyfleet.sh` |
| Console window | new `cmd` window | Terminal.app or iTerm2 | your terminal emulator, or a tmux window |
| `--test` / `--setup` shell | cmd.exe | /bin/sh | /bin/sh |

The orchestration lifecycle (spawn, wait, validate, commit, land, cleanup, the stall watchdog, kill and the delegate
guard) runs in CI on all three OSes against a stub `agy` ([`tests/smoke_test.py`](tests/smoke_test.py)).
The notes about real `agy` behaviour in `SKILL.md` were verified with agy 1.5.14 on Windows. If `agy` behaves
differently on your platform, please open an issue.

Over SSH or in a container there is no window to open, so `agyconsole.sh` prints the command instead. Run it
yourself, or use `sh agyconsole.sh --here`.

## FAQ

**Why not just let Claude use its own subagents?** You can, and often should. This is for when you want Gemini
models doing the work (cost, speed, a second opinion from another model family) while Claude keeps control of the
repository and the final say.

**Does this make agents safe to run unattended?** It makes them *accountable*. The audit catches what they did
wrong after the fact. Grant only narrow command prefixes (for example `command(python -m pytest)`, never a bare
`command(python)`), and never use `--dangerously-skip-permissions` unless you mean it.

**Where do agents write?** In `<repo>/../<repo>.agents/<id>`, next to your repo rather than inside it.

## License

[MIT](LICENSE)
