# AGENTS.md

Context for coding agents working with this repository. Read all of it before acting. [README.md](README.md) is the user guide; this file tells you what you need to act correctly.

For a machine handoff, follow the [operator steps](README.md#moving-to-another-machine) and the [Git handoff agreement](docs/operating-model.md#moving-an-unfinished-task-to-another-host).

## What Workboard is

Workboard runs coding agents from several subscriptions (Claude Code, Codex and any other agent CLI that runs unattended) on one git repository at once, as one delivery pipeline. It is a work queue plus a control room:

- It hands tasks to agent CLIs under time-limited leases, each in its own git worktree.
- An agent from a different harness reviews each result.
- Approved work is rebased, checked and pushed to the main branch in small linear commits.
- Builds run on a schedule, a person accepts or rejects each slice, and audits re-examine builds so defects become verified fixes.
- It reads each subscription's remaining allowance and paces work across them, queues heavy compiles so the machine does not thrash, and carries live operator directives to running workers and shims.

It is a Python 3.11+ command-line tool, `workboard`, with no dependencies outside the standard library. It runs on macOS and Linux, on one machine by default or across a coordinator and any number of worker hosts over SSH or HTTP(S) ([docs/multi-machine.md](docs/multi-machine.md)).

## Which job are you doing?

Work out which of these applies, then read that section.

| You were asked to | Read |
|---|---|
| Set up or run Workboard on some other project | [Using Workboard on a project](#using-workboard-on-a-project) |
| Change Workboard itself: fix a bug, add a feature, update the docs | [Working on Workboard](#working-on-workboard) |
| Complete a task handed out by Workboard (your prompt starts with `<!-- workboard role=... -->`) | Nothing here. Follow the "Working agreement", "Review assignment" or "Audit assignment" in your prompt; it is complete. |

## Vocabulary

| Term | Meaning |
|---|---|
| **Harness** | One configured agent CLI, usually one per subscription, in a `[harness.<name>]` block. |
| **Slot** | One worker process for a harness. `slots = 2` runs two agents of that harness at once. |
| **Task / slice** | One outcome, defined by a Markdown file in `workboard/tasks/`. A slice is a task once it is on its way to a build. |
| **Drain** | The fleet-wide pause (`workboard drain`): reviews and landing continue, no new authoring or audit job is handed out until `workboard resume`. |
| **Finish-only** | `workboard finish-only on`: reviews, takeovers and landing continue, and no `READY` task or never-run audit job is started until `workboard finish-only off`. |
| **Landing hold** | `workboard landing-hold on`: the landing step returns `landing_hold_all` without touching the queue or git, so main stays put (for example while a release builds from it) until `workboard landing-hold off`. |
| **Directive** | A live operator instruction or control action (`workboard directive set`): scoped guidance, claim hold, wrap-up, build cancellation or lease abort. |
| **Lease** | A time-limited claim on a task, kept alive by a heartbeat. A lost lease returns the task to the queue. |
| **Takeover** | A task whose last attempt ended without a result. The next author continues in the same worktree with notes. |
| **Compile queue** | Optional `[compile]` slots that heavy build commands (agents', guards', landings', builds') wait for, through PATH shims, with optional `warm = true` per-slot checkouts. |
| **Guard** | A fast check command (lint, focused tests) that must pass before review and again after rebase. |
| **Landing** | Rebase onto main, run guards, fast-forward push under a short lock, retire the worktree. |
| **Build / train** | A scheduled full build of main. Each records which slices it contains. A slice "rides" the first build whose cutoff it can make. |
| **Sign-off** | A person's accept or reject verdict on one slice of a build. A rejection creates a top-priority fix task. |
| **Pace** | For each subscription: `under`, `on`, `over` or `reserve`, from its remaining allowance and reset time. |
| **Intervention** | A decision Workboard leaves to a person, shown with the command that takes it. |
| **Audit** | A repeatable re-examination of one built commit of main by several agents. |
| **Audit job** | One claimable piece of an audit (`slice`, `checklist`, `verify`, `triage`), leased like a task but with no branch. |
| **Finding** | A defect recorded during an audit, with a permanent ID (`F-0001`) and the task that owns it. |
| **Root cause** | Findings that share one cause (`RC-0001`). Each has at most one fix task in flight. |

## The delivery cycle

1. **Plan:** a task file states one outcome. It becomes `READY` once its dependencies are `DONE`.
2. **Author:** a worker claims it (`CLAIMED`) and runs the agent in `.worktrees/<task>/` on branch `workboard/<task>`. The attempt reaches review only if the worktree is clean, the branch has commits (and is not the exact commit a reviewer already rejected), history is linear and every guard passes (`AWAITING_REVIEW`).
3. **Review:** an agent from another harness reads the branch and writes `{"passed": true|false, ...}` to the task's verdict file (`REVIEWING`).
4. **Land:** rebase, guard, locked fast-forward push (`LANDING`, then `DONE`).
5. **Build:** `workboard build` at the scheduled times records a manifest.
6. **Sign-off:** a person runs `workboard signoff accept|reject <task>`.
7. **Audit:** `workboard audit open` creates audit jobs for a build; findings become root causes with one fix task each, and a later audit verifies each fix.

Failures (quota stop, directive abort, crash, timeout, failed review, landing conflict) send the task to `NEEDS_TAKEOVER`; quota stops and `abort_leases` directives do not spend an attempt. After `max_attempts` failed attempts it goes to `NEEDS_TRIAGE` and waits for a person.

## Using Workboard on a project

### Set it up

```sh
pip install -e /path/to/workboard            # or: PYTHONPATH=/path/to/workboard python3 -m workboard ...
cd /path/to/project                          # a git repository with a remote and a main branch
workboard init                               # writes workboard.toml and workboard/tasks/example-task.md
printf '.workboard/\n.worktrees/\n' >> .gitignore
```

Then edit `workboard.toml`:

1. **`[guards] commands`:** the project's fast checks, each under about a minute. Never the full test suite or the release build; those belong in `[build] command`.
2. **One `[harness.<name>]` block per agent CLI or subscription.** Uncomment the Claude Code and Codex examples or add your own. Each needs `command`, `prompt` (`stdin`, `arg` or `file`), `slots`, `usage` (`claude-code`, `codex`, `command` or `none`) and `quota_patterns`. Configure at least two harnesses from different vendors if you can; cross-review depends on it.
3. **`[project] rules`:** the target project's own `AGENTS.md` or equivalent, so every agent gets the project's rules.
4. **`[build]`:** `schedule` (for example `["12:30", "20:30"]`) and `command`. Then add `workboard build` to cron or launchd at those times.
5. **Optional `[compile]`:** set `slots` (about RAM divided by peak GiB per heavy build) and `[compile.tools.<tool>]` rules (`subcommands`, `flags`, `value_options`, and `warm = true` when task worktrees benefit from sharing one warm incremental checkout per slot).
6. **Optional `[audit]`:** add checklists under `workboard/audits/*.md` and configure `prepare`, `refs_command`, `regression_paths` and `trailer` if they differ from the defaults.

### Write tasks

One file per outcome in `workboard/tasks/`:

```markdown
---
id: export-csv
title: A user can export the report as CSV
priority: 100
paths: [src/report, tests/report]
depends_on: []
---
## Outcome
One sentence a user or engineer could check.

## Acceptance
- An observable result that is either true or false.
- The smallest test that fails without the change.

## Notes
What the agent cannot learn from the repository: the decision behind it, the edge case, what was tried before.
```

A good task fits in one lease (60 minutes by default), touches few paths, and has acceptance criteria a reviewer can check without asking anyone. Split anything larger. Use `depends_on` for order, not for grouping.

### Run it

```sh
workboard sync          # load task files; run again after editing them
workboard status        # tasks, subscription pace, the next build, interventions
workboard up            # start the configured workers in the background
workboard dashboard     # control room at http://127.0.0.1:8787
```

To check and steer a running fleet:

- `workboard board` lists every task, `workboard show <task>` shows one task's history, `workboard events` prints the event log, and logs are in `.workboard/logs/`.
- `workboard drain` pauses new authoring and audit claims while reviews and landing finish in-flight work; `workboard resume` lifts it.
- `workboard finish-only on|off` finishes started work (reviews, takeovers, landing) and starts nothing new; `workboard landing-hold on|off` holds every landing so main does not move.
- `workboard directive set --mode instruction|pause_claims|wrap_up|cancel_builds|abort_leases --message "..."` (with optional `--harness`, `--role author|review|audit|interactive`, `--task <glob>`, `--ttl-min <n>`, `--kill-builds`) sends live instructions, pauses scoped claims, wraps up mid-turn work, stops tracked compiles, or aborts matching leases without spending attempts (`workboard directive list`, `workboard directive clear <id>|--all`).
- `workboard audit open|status|jobs|findings|show|decide|requeue|reconcile|report` runs build audits and tracks findings (`F-NNNN`) through root causes (`RC-NNNN`) to verified fixes.
- `workboard run --session <name> -- <command>` records a foreground job, `workboard jobs` inspects it, and `workboard message send|inbox|ack` manages a local session inbox.
- `workboard move-check` inventories project Git work, in-flight tasks and managed jobs in the project database before moving machines, and `workboard move-archive --apply` snapshots dirty worktrees on a scratch index, pushes unique refs and stashes to `refs/archive/<date>/`, and confirms them on the remote.

### Rules when operating Workboard

- Change state only through `workboard` commands. Never edit `.workboard/workboard.db`, and never move a task by hand.
- Never delete a worktree under `.worktrees/` yourself, and never push to main outside Workboard's landing.
- Never stop agents or compiles by process name (`pkill`, `killall`). Use `workboard down` (or `workboard down --now`) for workers, and `workboard directive set --mode cancel_builds --message "..."` for tracked compiles.
- Decisions listed by `workboard interventions` (including `workboard audit decide` on proposed `wont-fix` findings) belong to a person unless they told you to take them.
- Harness commands run agents unattended with full permissions in their worktree. Do not configure them on a machine or account that holds anything an agent should not touch, and say so if you are asked to.

## Working on Workboard

### Layout

```
workboard/            the package; the `workboard` command is workboard.cli:main
  cli.py              argument parsing and the commands; thin, delegates to the modules below
  config.py           loads workboard.toml into Config and Harness dataclasses
  template.py         the files `workboard init` writes; update it with every config change
  tasks.py            parses task Markdown files and syncs them into the database
  store.py            SQLite schema, connections, one-transaction writes, the event log
  queue.py            the task state machine: claim, heartbeat, finish, land, requeue, cancel
  worker.py           the worker loop: claim, run the agent, judge the evidence, land
  harness.py          runs one agent CLI: own process group, heartbeat, deadline, quota detection
  prompt.py           renders the text each agent receives
  gitops.py           worktrees, guards, the landing lock, rebase and push
  compile_queue.py    the compile queue: PATH shims, slot locks, the event log and its view; runs on its own as the shim
  usage.py            reads subscription allowance from local caches; burn rate, pace, claim verdict
  train.py            the build schedule: which build each slice is going for
  builds.py           runs builds, writes manifests, records sign-off verdicts
  audits.py           audits of a build: audit jobs and their leases, findings, triage, fix reconciliation, reports
  interventions.py    the decisions shown to a person, with the command that takes each
  activity.py         foreground job tracking and local session messages
  team.py             the team board: a Unix-socket server, work items, findings and their four-eyes checks, agreed updates and feedback, and the connector role for accounts that carry facts to and from a record kept elsewhere; own database
  duties.py           the part of the team board about standing duties, gaps, who does what, and members that stopped working; `Team` inherits it, and it writes only through the board's own log and items
  team_mcp.py         stdio MCP server for `workboard team`, so interactive agents on a workstation or over SSH can inspect `pulse`/`history`, announce `active_work`, and notify or answer the operational team
  refused.py          the one error a team board answers with
  mbr.py              the optional Move Big Rocks connector: one process under its own account that carries facts between the team board and one workspace through the `mbr` command-line tool; the only module that reads a credential
  directives.py       scoped operator directives and tracked active compiles
  movecheck.py        `workboard move-check` and `move-archive`: audit and archive local work before moving machines
  coordinator.py      multi-machine host registry, per-host tokens, HTTP `/v1/*` and SSH `coordinator-rpc`, `LocalBackend`/`RemoteBackend`, and the `[team_board]` operational bridge
  control.py          starts, resizes and stops workers; the closed list of dashboard operations
  dashboard.py        the local control-room page and its HTTP handler
tests/                unittest suite: real git repositories and a fake agent CLI
docs/                 operating-model.md (the git rules), multi-machine.md (multi-host & beyond-LAN guide), vision.md
```

### Invariants

Keep all of these. A change that needs to break one needs the user's agreement first.

1. **Standard library only.** No third-party dependency, including for tests. Python 3.11 or newer.
2. **Every task status change goes through `queue.py`,** inside one `store.write()` transaction, and records exactly one event with its actor. `tasks.py` inserts new tasks as `BLOCKED` and refreshes task definitions without touching progress; `audits.py` owns audit jobs and findings; `directives.py` owns operator directives and tracked builds (each inside `store.write()` with an event).
3. **Task and directive text is data.** Briefs, titles and directive messages are passed as text. Never `eval` them, never format them twice, never build a shell command from them.
4. **Processes are stopped by identity** (`os.killpg` on the group the harness started, or the exact PID `compile_queue` recorded in `active_builds`). Never by name or pattern.
5. **The landing lock covers only fetch, check and push.** Guards and rebases run outside it.
6. **A worktree with uncommitted changes is never removed automatically,** and `move-archive` or `warm` compile snapshots read it through a temporary `GIT_INDEX_FILE` so its working tree, index and stash are untouched.
7. **Usage readers only read local files or the configured command.** They never call a provider, never read a credential, and never raise into a caller. Unknown or stale usage means "no opinion".
8. **Workboard never lowers total throughput on its own,** except stopping a harness at its reserve. Trade-offs become interventions.
9. **A quota stop or `abort_leases` directive is not an attempt.** Quota cools the harness down; both return the task or audit job without spending an attempt. An exact commit SHA a reviewer rejected (`review_rejections`) cannot return to review unchanged.
10. **The dashboard binds to loopback.** Every write needs the page token in its custom header and a loopback `Host`. Only the operations listed in `control.py` exist.
11. **A reviewer that writes no verdict has not rejected anything.** The review is offered to another harness.
12. **Every audit job and finding change goes through `audits.py`,** inside one `store.write()` transaction, and leaves an event. Fix tasks are created with `tasks.insert` in the same transaction as their root cause.
13. **A finding is fixed only by evidence and verified only by a later audit.** `fixed` needs a landed trailer on a commit that touches a regression path; `verified` needs a verify job in a later audit. Only a person turns a proposed `wont-fix` into a decision.
14. **The audit checkout stays at its commit.** An agent's change to it is saved as a patch in the job's evidence and undone before the job is judged.
15. **The compile queue only decides when and where a command starts.** The shim checks active directives, waits for a slot (optionally checking out a scratch-index snapshot in the slot's warm directory when `warm = true`), and `exec`s the real tool with the same arguments, so process IDs, signals and exit codes are the tool's own. A logging or database read failure never affects a normal build, and the release watcher holds neither the slot nor the build's pipes.
16. **The team board trusts the kernel, not the caller.** A member (or the owner, when `person_uid` is set in `[team]` to an account distinct from every member) is the account at the other end of the socket (`peer_uid`), never a name in a request. Only the relay or that proven owner account records what the person said; only the relay reads or marks the outbound message queue (`outbox`, `sent`); and the owner account never fills a four-eyes finding step. Text from outside is stored apart, marked, and withheld from members not allowed to read it. The log is append-only.
17. **A team-board finding passes two four-eyes checks.** An item of kind `finding` (not an audit finding) is built only after a member other than its finder checked it at the source (`validate`), and is closed only by a member other than the one who fixed it (`confirm`), or by a member other than its finder who refutes it. The board decides both from the proven account at the socket. No verb lets one member fill both sides of either check, and each step leaves one log entry. Only a member who may check is that second member: never the relay, never a connector, and never a member whose settings say `checks = false`. A team in which fewer than two members may check is refused when its settings are loaded. No connector, relay or member with `checks = false` can move a finding past either check, and nothing outside the board can close one: a connector's `outside_close` on a finding is news in the log and changes nothing else.
18. **A team-board connector carries facts and takes no part.** A member entry with `connector = "<prefix>"` is still the account at the socket (invariant 16), never a name in a request. It may only add items whose ref starts with its own prefix (never a finding, and a record whose item was closed only with `again=yes`), add news to them (`outside_note`, which changes nothing but the log), close an open one whose record was closed outside (`outside_close`, which for a finding is only news and closes nothing), and read what members did with them (`outside_log`, which never returns text from outside, the connector's own entries, or another prefix's items). Every other verb is refused. It is not a worker and not the relay: nothing is offered or handed to it and it never fills a four-eyes step. A pause does not stop it, it has its own hourly limit, and the board records each call it accepted and names a connector that goes quiet.
19. **The Move Big Rocks connector reads, notes and proposes, and nothing else.** `workboard/mbr.py` is the only module that reads an external service credential (`coordinator.py` reads only a worker host's own Workboard bearer token when talking to your coordinator), and it reaches Move Big Rocks only through the `mbr` command-line tool. Every command passes `allowed()` in `Tool.run`: the reads (`incidents`, `issues` and `cases` with `list` or `show`, and `operations wait`) and `operations prepare` and `operations propose`, whose input is a `case.note` or a `case.resolve` in a private file. It never approves, replies, assigns or sets a status. The child is run from an argument list, never a shell, with a timeout and an environment of five names. The token is read each round from a file of mode 600 that belongs to the calling account, lives only in that environment, and is never on a command line, in the state file, in the output or on the board. The decisions are plain functions (`decide`, `alerts`, `with_alerts`, `note_text`, `resolve_reason`, `classify`, `allowed`); only `Tool` and `Connector` touch the tool, the socket or the disk. The connector acts only on the signal, status, severity and changes to the safe alert list of a record, never on a revision or a time of change, so its own notes never come back as news. Closure comes only from a status it read, never from a record that is missing, and a list of which a page failed is not used. An incident is closed only when its case is resolved or closed and its signal has explicitly recovered, so a signal that fires on a resolved case comes in once and stays; a resolve is never proposed for a case whose own status is already resolved or closed. A finding the board kept open is told of the closure once (invariant 17). An incident item names its alerts, read with `incidents show`: only the name and the status of an alert are kept, a name only when it is a plain word, and never a fingerprint, a label or an annotation; an incident is never held back when that read fails. Text of strangers reaches the board only in `outside=`, masked; the words of Move Big Rocks about a failure never reach it, only one of six codes. One board log entry has one idempotency key for its note and one for its proposal to resolve, saved with the exact proposal before it is sent; after an uncertain outcome the same proposal is sent again, and the place in the board's log moves on only when the write is known to be there or was refused for good. A failed round never ends the loop.
20. **A team-board duty always has two members, and no member changes that alone.** The owner and the stand-in are two different members who may check. A proposal counts only from the yes of a member other than the one who made it. Members cannot end a duty; only the relay (`drop_duty`) or the settings can. The board itself turns what nobody did, and a member that cannot work, into one open item each (refs `duty:` and `member:`, which nobody else may write), under the name `board`, which no account may have. A pause and the time the server was down never count against anybody.

### Making a change

1. Read the module that owns the behaviour (see the layout) and its tests.
2. Write or change a test first. `tests/test_flow.py` drives the real worker loop end to end, `tests/test_queue.py` covers the state machine, `tests/test_control_room.py` covers usage, prompts, builds, interventions and the dashboard, `tests/test_audit.py` covers audits, `tests/test_compile_queue.py` covers compile slots and warm checkouts, `tests/test_directives.py` covers live directives, build cancellation and review guards, `tests/test_activity.py` covers foreground jobs and session inboxes, `tests/test_team.py` covers the team board (its `Findings` and `NoChecks` classes hold invariant 17, its `Connector` and `ConnectorLimits` classes invariant 18, and `Connector` also proves that `outside_close` never closes a finding, and `Socket` proves that the account, not the request, names a connector), `tests/test_duties.py` covers duties, gaps, a changed division and members that stopped, and holds invariant 20, `tests/test_mbr.py` covers the Move Big Rocks connector and holds invariant 19 (its `Text`, `Records`, `Decisions`, `Outward`, `Failures` and `Commands` classes are small cases over the plain functions and the guarded door to the tool, `Files` covers the settings and the credential file, and `Live` runs whole rounds against a real board server and the stand-in tool), and `tests/test_move_check.py` covers `move-check` and `move-archive`. `tests/fake_agent.py` stands in for an agent CLI: it reads the `<!-- workboard role=... -->` header of its prompt and acts on it. `tests/fake_mbr.py` stands in for the `mbr` tool: it serves records from a JSON file, records every argument list and the names of the environment variables it was given, and fails in the ways a test asks for. No test runs the real tool or reaches a server.
3. Run the suite: `python3 -m unittest discover -s tests -t .` It needs git and no network.
4. When behaviour or configuration changes, update in the same change: [README.md](README.md), `template.py` for any `workboard.toml` key, this file if a rule or the layout changes, and [CHANGELOG.md](CHANGELOG.md).

### Style

- Type hints everywhere, `from __future__ import annotations` at the top of each module.
- Every module starts with a docstring stating what it owns. Functions are small and named for what they do.
- User-facing text is plain English, with no jargon a newcomer would have to look up.
- Errors a user can fix are reported as a message and an exit code, not a traceback.
