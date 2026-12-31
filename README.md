# Workboard

```text
__        __         _    _                         _
\ \      / /__  _ __| | _| |__   ___   __ _ _ __ __| |
 \ \ /\ / / _ \| '__| |/ / '_ \ / _ \ / _` | '__/ _` |
  \ V  V / (_) | |  |   <| |_) | (_) | (_| | | | (_| |
   \_/\_/ \___/|_|  |_|\_\_.__/ \___/ \__,_|_|  \__,_|

          a control tower for subscription stacking
```

[![tests](https://github.com/adrianmcphee/workboard/actions/workflows/tests.yml/badge.svg)](https://github.com/adrianmcphee/workboard/actions/workflows/tests.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
![dependencies: none](https://img.shields.io/badge/dependencies-none-brightgreen)
[![licence: MIT](https://img.shields.io/badge/licence-MIT-lightgrey)](LICENSE)

**You bought several all-you-can-eat agent subscriptions. Workboard helps you eat at all of them at once, without the agents fighting over the plates.**

It runs coding agents from several subscriptions on one repository as one delivery pipeline: every plan paced against its allowance, every result checked by another vendor's agent, every approved slice landed on main, and one page where you make the decisions the agents shouldn't.

```text
        +-------------------------------+
        |  plan C   cooling down        |   hit its limit: task requeued, no attempt lost
        +-------------------------------+
        |  plan B   under pace          |   has allowance to spare: takes the next task
        +-------------------------------+
        |  plan A   reviewing           |   checking plan B's homework
        +-------------------------------+
                        |
                        v
     one queue --> review --> main --> scheduled build --> you sign off
```

*I built Workboard to run my own stacked subscriptions, found it more useful than I expected, and decided to share it. (Adrian McPhee)*

![Workboard running a synthetic project: eight tasks claimed by three agents, reviewed across vendors, landed, built and signed off](docs/images/demo.gif)

*A synthetic demo: eight tasks on a made-up shop, three stand-in agents named after real CLIs, a review that fails once, a build, and one rejected slice turning into a fix task.*

The same run in the web console (`workboard dashboard`): what each plan has left, the build train with the slices in flight, sign-off with accept and reject buttons, every task and the event log, refreshing live on your own machine.

![The Workboard web console during the synthetic run: task counts, subscription pace with worker controls, the build train, sign-off and the task list](docs/images/dashboard.gif)

Workboard is a work queue and a control room. It hands tasks to agent CLIs (Claude Code, Codex, or any other that runs unattended), has an agent from a different vendor review each result, lands approved work on your main branch, and shows one page where a human sees what is happening and makes the decisions the fleet should not make for itself.

Python 3.11 or newer, standard library only, macOS and Linux. It runs on one machine out of the box, and scales across several machines over SSH or HTTP(S) with one coordinator and stateless worker hosts ([docs/multi-machine.md](docs/multi-machine.md)). Early software: version 0.1, interfaces may change.

If you are a coding agent, read [AGENTS.md](AGENTS.md) first.

## Why it exists: subscription stacking

Subscription stacking means paying for several flat-rate agent plans from different vendors and running them side by side. It sounds extravagant until you price the alternative. Over one month that included a busy delivery week, one developer's three agent tools recorded about 49 billion input tokens (97% of them cached) and 144 million output tokens in their local logs. Repriced at Together's listed GLM-5.3 API rates, that month would have cost about $14,900. The three subscriptions cost about $600 for the same month, roughly 25 times less. Repricing doesn't show that an open model would need the same tokens or give the same results, but for this workload the gap is large.

The busiest week shows what a super-heavy user stacking subscriptions looks like: about 25 billion input tokens and 106,000 model calls in seven days. Kept up for a month, that pace would be about $32,000 at the same rates, 53 times the subscriptions and more than half the list price of a dedicated 8-GPU server, for one person.

Each subscription caps usage, though, which is why heavy users stack several. Doing that by hand, with a dozen terminals and a spreadsheet of reset times, creates new problems. Workboard exists to solve them.

| Problem with several subscriptions in parallel | How Workboard handles it |
|---|---|
| **Allowances run out unevenly.** Each plan has its own windows and resets. One runs dry mid-afternoon while another expires unused. | It reads each subscription's remaining allowance and reset time, works out whether it is under, on or over pace, and steers new work towards the plans with allowance to spare. A plan at its reserve stops taking new work until it resets. |
| **A quota error wastes work.** An agent stops mid-task when its plan hits a limit. | A quota error is recognised from the agent's output. That harness cools down, and the task goes back to the queue without using up an attempt. The next agent continues in the same worktree with notes on what was done. |
| **Agents tread on each other.** Several agents in one checkout overwrite each other's files. | Every task gets its own branch and worktree. Tasks declare the paths they expect to touch, and fresh work is steered away from paths already in flight. |
| **Sessions die and work is lost.** A closed terminal, a crash, a laptop lid. | Work is held under a lease with a heartbeat. A lost lease returns the task to the queue, and the worktree and handoff notes are kept for the next author. |
| **Nobody checks the work.** One vendor's agent marking its own homework repeats its own blind spots. | Each result is reviewed by an agent from a different harness before it lands. When you reject a slice later, the tally counts against both its author and its reviewer, so you can see which harness writes work you reject and which one passes it. |
| **Merging becomes the bottleneck.** Many finished branches queue up and conflict. | Branches are rebased and checked outside any lock; only the push holds a lock, for a second or two. A conflict goes back to an author with the conflicting files named. |
| **The machine saturates.** Every agent runs the full build. | Only fast guard commands run per task. The full build runs on a schedule against the combined main branch. New work pauses when load is too high or disk too low. |
| **Too much to watch.** Dozens of sessions, no overview. | One dashboard and `workboard status` show every task, every subscription's pace, the next build, and the decisions waiting on a human, each with the command or button that takes it. |
| **Nobody knows what is on main.** | Builds happen at fixed times, record exactly which tasks they contain, and a human accepts or rejects each one. A rejection becomes the next top-priority task. |
| **Stopping one agent kills the others.** Killing by process name takes out every agent running the same tool. | Each agent runs in its own process group and is stopped by that group only. |

## What it does not solve

- **Subscription terms.** Some vendors treat automated, unattended use differently from interactive use, and some plans exclude it. Check each vendor's current terms before running a fleet on a personal plan.
- **Permissions.** Agents run unattended with permission to edit files and run commands in their worktree. The human checkpoint is at review and build sign-off, not per command. Run the fleet on a machine and account where that is acceptable, and keep client or regulated code out unless you add a sandbox around the agents.

## The Workboard delivery cycle

Every task goes through the same seven stages. Each stage has one gate that decides whether the work moves on, and it is always clear whether an agent, Workboard or a person makes that call.

```
 workboard/tasks/*.md
       |
       v
  +---------+  lease   +-----------------+  evidence  +-------------------+  approved  +----------------+
  |  queue  | -------> | author          | ---------> | reviewer          | ---------> | land on main   |
  |         |          | harness A,      |            | harness B,        |            | rebase, guard, |
  |         |          | own worktree    |            | another vendor    |            | locked push    |
  +---------+          +-----------------+            +-------------------+            +----------------+
       ^                 | quota, crash,                | rejected                     | conflict
       |                 | timeout                      |                              |
       +-----------------+------------------------------+------------------------------+
                  takeover: back to the queue, same worktree, notes attached

  main --(scheduled build)--> build record --> human sign-off --> a rejection becomes a top-priority fix task
       --(audit of a build)--> audit jobs --> findings --> triage --> one fix task per root cause --> verified next audit
```

| Stage | What happens | Gate to move on | Decided by |
|---|---|---|---|
| **1. Plan** | A task file states one outcome, how to tell it is done, the paths it expects to touch and what it depends on. | Every dependency is done. | A person writes the task; an agent may draft it. |
| **2. Author** | A worker claims the task under a lease. An agent works in the task's own worktree and commits to the task branch. | Evidence: the worktree is clean, the branch has commits (and is not a commit review already rejected), history is linear, every guard passes. | The authoring agent, checked by Workboard. |
| **3. Review** | An agent from a different harness reads the branch against the brief and writes a verdict. | A pass, or a fail with defects that point at lines. | The reviewing agent. |
| **4. Land** | The branch is rebased onto main, guarded again, and pushed as a fast-forward under a short lock. Its worktree is retired. | The guards pass on the rebased commit and main has not moved. | Workboard. |
| **5. Build** | At fixed times the head of main is built in full, and the build records which slices it contains. | The build command passes. | Workboard, on a schedule. |
| **6. Sign-off** | A person accepts or rejects each slice in the build. | A rejection becomes the next top-priority task, with the note as its brief. | A person. |
| **7. Audit** | Agents re-examine a build: each newly landed slice against its brief, plus your checklists. Defects become findings, findings become fix tasks, and a later audit verifies each fix. | A finding closes only when a later audit confirms the fix in a build. | Agents audit and triage; a person decides what is not worth fixing. |

When an attempt ends without a result (a quota stop, a crash, a timeout, a failed review or a landing conflict), the task goes back to the queue as a takeover. The next author continues in the same worktree, with notes on what happened.

### Why it works this way

- **One trunk, small slices.** Work lands directly on main in small, linear commits. There are no long-lived branches and no pull-request queue, because every place where finished work waits becomes the bottleneck once many agents work at once.
- **Evidence before opinion.** An attempt reaches review only when mechanical checks pass, so reviewers spend their time on whether the work is right, not on whether it builds.
- **A different vendor reviews.** Models from one vendor tend to share blind spots. A reviewer from another vendor catches more, and the sign-off tally shows which harness writes work you reject and which one lets it through.
- **Fast checks per slice, the full build per wave.** Guards are cheap enough to run on every landing. The expensive build runs once per scheduled wave, so its cost does not multiply with the number of agents.
- **Lock as little as possible.** Landing locks only the push, for a second or two. Paths are a notice board, not a lock: most parallel edits merge cleanly, and the ones that do not are cheaper to fix than to prevent.
- **People decide in batches.** No agent waits for a person to approve a step. A person judges finished slices at each build, decides how fast to spend each subscription, and deals with tasks that keep failing. Attention goes to outcomes, where it adds the most.
- **Failure is normal.** Quota stops, crashes and conflicts are expected when many agents run on capped plans. Each one returns the task to the queue with its work and notes intact.

[docs/operating-model.md](docs/operating-model.md) states the full set of git rules and the reason for each. [docs/vision.md](docs/vision.md) describes where Workboard is going: several machines, a mobile control room, and working alongside Herdr.

## Workboard and Herdr

[Herdr](https://herdr.dev) is an open-source terminal multiplexer built for coding agents. Workboard is a work queue. They solve different problems, and **you don't need Herdr to use Workboard**: Workboard runs its agents headless and needs only Python and git.

| | Herdr | Workboard |
|---|---|---|
| **Owns** | Terminals and agent sessions | The work: tasks, review, landing, builds, pace |
| **Knows** | What each agent is doing right now: working, blocked, done | What each agent should do next, who checks it, and when it lands |
| **You use it to** | Watch agents, type into them, keep sessions alive, reach them remotely | Hand out tasks, land checked work on main, decide in batches |
| **Needs the other** | No | No |

### Using them together today

Run Workboard's long-lived processes in Herdr panes, so they survive a closed laptop or a dropped SSH connection, and you can check in from another machine with `herdr --remote`:

```sh
herdr                                         # start or attach a Herdr session, then in its panes:
workboard dashboard                           # pane 1: the control room on http://127.0.0.1:8787
workboard up && workboard status              # pane 2: start the headless workers, check on them
tail -f .workboard/logs/<task>-author-*.log   # pane 3: follow one agent's output
```

Your own interactive agent sessions can live in other Herdr panes as usual; Workboard doesn't touch them.

### What's coming

A **Herdr runner**: Workboard will launch each agent in a Herdr pane instead of headless, so you can attach to any of them from your desktop or from Herdr's mobile app (which connects through herdr-core), and an agent Herdr reports as blocked will show up as a Workboard intervention. Leases, review and landing stay in Workboard. Herdr's socket API is marked unstable before its 1.0, so the runner will sit behind a small adapter, and headless stays the default. [docs/vision.md](docs/vision.md) has the details.

## Requirements

- Python 3.11 or newer. There are no other dependencies.
- Git, and a repository whose remote you can push to.
- At least one agent CLI with a non-interactive mode. Two or more from different vendors is what the cross-review and pacing are for.

## Install

```sh
pipx install git+https://github.com/adrianmcphee/workboard    # or: pip install git+https://github.com/adrianmcphee/workboard
```

Either provides the `workboard` command. From a clone, `pip install -e .` installs it in editable mode, and `python3 -m workboard` runs it without installing.

## Quick start

```sh
cd your-project
workboard init                      # writes workboard.toml and workboard/tasks/example-task.md
printf '.workboard/\n.worktrees/\n' >> .gitignore
$EDITOR workboard.toml              # enable one [harness.*] block per subscription
workboard sync                      # load task files into the queue
workboard up                        # start the workers each harness is configured for
workboard dashboard                 # http://127.0.0.1:8787
```

`workboard status` prints the same picture in the terminal.

## Tasks

A task is a file in the tasks folder (`workboard/tasks/` by default):

```markdown
---
id: sign-in-with-email
title: A user can sign in with an email link
priority: 100
paths: [src/auth, tests/auth]
depends_on: [user-table]
lease_min: 60
harness: claude
---
## Outcome
...
```

| Field | Meaning |
|---|---|
| `id` | Lowercase name, also used for the branch and worktree. Defaults to the file name. |
| `title` | One line stating what a user or engineer can do once it lands. |
| `priority` | Higher is claimed first. Default 100. |
| `paths` | Where the task expects to write. Advisory: fresh work is steered away from paths already in flight, and never refused. |
| `depends_on` | Tasks that must be done before this one is ready. |
| `requires` | Host capability tags required to author and land this slice (for example `[macos, xcode]`). Empty matches any host. |
| `team_item` | Optional `workboard team` item number linked to this slice; landing posts a completion note with the commit SHA. |
| `lease_min` | Minutes an author gets per attempt. |
| `harness` | A mild preference for which harness authors it. |

Everything after the header is the brief. It is passed to the agent as text and never evaluated.

`workboard sync` adds new files and refreshes the definition of existing tasks without touching their progress. Removing a file does not remove a task; `workboard cancel` does. `workboard add` queues a task that has no file.

## Configuration

`workboard init` writes a commented `workboard.toml`. The parts that matter most:

```toml
[project]
rules = ["AGENTS.md"]                        # appended to every prompt, for every vendor

[guards]
commands = ["make lint", "make test-fast"]   # must pass before review and after rebase

[review]
cross_harness = true                         # prefer a reviewer from a different harness

[build]
schedule = ["12:30", "20:30"]
command = "make release-candidate"

[usage]
policy = "enforce"                           # enforce | advise | off
reserve_pct = 3                              # stop authoring on a plan with this little left
```

### One harness per subscription

A harness is any command that takes a prompt and works in the current directory. Give each subscription its own block:

```toml
[harness.claude]
command = ["claude", "-p", "--dangerously-skip-permissions"]
prompt = "stdin"
slots = 2
usage = "claude-code"
quota_patterns = ["usage limit", "rate_limit", "hit your limit"]

[harness.codex]
command = ["codex", "exec", "--dangerously-bypass-approvals-and-sandbox", "-"]
prompt = "stdin"
slots = 2
usage = "codex"
quota_patterns = ["usage limit", "insufficient_quota", "429 Too Many"]
```

| Field | Meaning |
|---|---|
| `command` | The CLI and its arguments. `{worktree}`, `{prompt_file}` and `{model}` are substituted. |
| `prompt` | How the prompt arrives: `stdin`, `arg` (the final argument) or `file` (via `{prompt_file}`). |
| `model`, `model_flag` | When both are set, `model_flag model` is appended to the command. |
| `slots` | How many agents of this harness run at once. |
| `quota_patterns` | Regular expressions that mark the agent's output as a quota stop. |
| `cooldown_min` | How long a harness rests after a quota stop. Default 30. |
| `usage`, `usage_command` | Where its remaining allowance is read from (see [Subscriptions and pace](#subscriptions-and-pace)). |
| `account` | Optional subscription label shared across hosts signed in to the same plan, so the coordinator paces that subscription once across machines. |
| `env`, `env_unset` | Environment variables to set or remove for this agent. |

Agents run unattended inside the task worktree, so the command needs whatever flag lets that CLI edit files and run commands without asking. Read your CLI's documentation on what that grants.

The harness name is what cross-review compares. Two harnesses on the same vendor count as different, so where independence matters, make sure at least two vendors are configured.

### A pay-per-token harness for overflow

A harness does not have to be a subscription. An agent CLI pointed at a per-token provider, such as Codex with a profile for an open model, can take work when every plan is at its reserve. Report its spend against a monthly budget through `usage = "command"`, and the same pacing applies:

```toml
[harness.codex-open]
command = ["codex", "exec", "--profile", "glm", "--dangerously-bypass-approvals-and-sandbox", "-"]
prompt = "stdin"
slots = 1
usage = "command"
usage_command = ["./scripts/spend.sh"]   # your script: spend as a share of the monthly budget
```

## How a task moves

```
BLOCKED -> READY -> CLAIMED -> AWAITING_REVIEW -> REVIEWING -> LANDING -> DONE
                       |                              |            |
                       +------> NEEDS_TAKEOVER <------+------------+
                                      |
                                NEEDS_TRIAGE
```

- **NEEDS_TAKEOVER:** an attempt ended without a result, a review rejected the branch, or landing hit a conflict. The worktree and a notes file are kept, and the next author continues from them. A harness that just failed a task is the last choice to take it again, and the exact commit SHA a reviewer rejected cannot return to review unchanged.
- **NEEDS_TRIAGE:** the attempt limit was reached. Workers stop claiming the task until a human runs `workboard requeue`.
- **A quota stop or a directive abort is not an attempt.** When an agent's output matches a `quota_patterns` entry, that harness cools down and the task returns to the queue without spending an attempt. Ending a lease with `workboard directive set --mode abort_leases` also preserves its attempt count.
- **A reviewer that writes no verdict has not rejected anything.** The review is offered to another harness.
- **Authors build and test only what their task touches,** one heavy command at a time, and end their notes with a `## Commands run` section. Reviewers judge the tests from that record and the guards, and never fail a branch for how it was built. A command the brief names for its acceptance runs once, near the end.
- **Every build and test runs in the foreground.** An unattended agent turn ends when the agent stops issuing commands, so a build left in the background to wait for a compile slot dies with the turn and the attempt is lost. Every prompt tells agents to wait for each build in the same command and never to end the turn waiting for a notification. A harness that launches Claude Code (a command named `claude`, or `usage = "claude-code"`) also runs with `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1`, unless its own `env` sets that variable.

Every transition is one transaction and one row in the event log, with the actor that caused it (`workboard events`, `workboard show <task>`).

## The compile queue

Several agents building at once can run a machine out of memory long before it runs out of cores: the memory compressor and swap then slow every build down together. `[compile]` puts heavy builds in a queue with a fixed number of slots, so extra builds wait their turn instead of thrashing.

```toml
[compile]
slots = 3                     # about RAM / peak GiB of one heavy build

[compile.tools.cargo]
subcommands = ["build", "test", "check", "clippy", "nextest", "run", "bench", "rustc", "doc"]
value_options = ["-C", "--config", "-Z", "--color"]
warm = true                   # build in one fixed checkout per slot so incremental caches stay warm across worktrees

[compile.tools.cmake]
flags = ["--build"]
```

- Every agent, guard, landing and scheduled build runs with a shim directory first on its `PATH`, one shim per tool listed. A heavy invocation (a listed subcommand as the first word, or a listed flag anywhere; the value after a `value_options` entry is skipped) holds one slot for its whole life. Anything else, and anything started inside a heavy command, runs straight away.
- With `warm = true` on a tool, each slot owns a fixed checkout under `.workboard/compile/worktrees/slot-<n>`. The shim snapshots the caller's working tree (including uncommitted edits and new files) on a temporary Git index without touching the caller's own index or stash, checks that snapshot out in the slot (rewriting only changed files so timestamps and incremental compiler outputs stay warm across task worktrees), and remaps checkout-relative path arguments. A worktree prefers the slot it built in last. Set `WORKBOARD_WARM=0` to build in place for one command.
- Waiters line up behind one queue lock, so a build that just arrived never overtakes one that has waited for minutes.
- Every heavy command appends `queued`, `acquired` (with `wait_s`), `released` (with `hold_s`) and, if it was stopped while waiting, `abandoned` to `.workboard/compile/events.jsonl`, with the working directory, the command and a memory reading (total, share available, and the compressor size on macOS). Use it to size `slots` from measurements rather than guesses.
- `workboard status` and the dashboard show slots held, builds waiting, the longest wait and free memory. When builds wait longer than `alert_wait_min` while at least `alert_free_pct` of memory is free, an intervention says the slot count is what holds them back.
- The queue only governs commands that resolve through `PATH`. A build started outside Workboard, or one that names a tool by absolute path, is not queued.

## Landing

Creating a local task worktree takes one repository lock across the fetch and branch creation. Other workers can use the repository as soon as the worktree is ready.

With `[land] command` empty, Workboard lands a branch itself:

1. Fetch, then rebase the branch onto main. A conflict aborts the rebase, names the conflicting files, and returns the task to an author.
2. Run the guards on the rebased branch.
3. Take the landing lock, fetch again, and push the exact guarded commit to main if main has not moved. If it has, release the lock and start again.

The landed task's worktree and branch are then removed. A worktree with uncommitted changes is never removed.

`workboard landing-hold on` pauses all of this: no rebase, guard or push runs until `workboard landing-hold off` (see [Commands](#commands)).

Set `[land] command` to use your own landing script instead. It runs in the task worktree with `WORKBOARD_TASK` and `WORKBOARD_BRANCH` set, under the same lock.

Workboard records the original candidate commit if it is on remote main. A
script that replays the candidate must write the full source and landed commit
IDs, separated by whitespace, to the file at `WORKBOARD_LAND_RESULT`. The
original candidate is available as `WORKBOARD_SOURCE_OID`. Write the result
only after the push succeeds. Workboard checks the source ID and confirms the
reported commit is on freshly fetched main before marking the task done.
Workboard retains a task worktree or branch that has advanced beyond both
commit IDs.

## Builds and sign-off

`workboard build` checks out the head of main in its own worktree, runs `[build] command`, and writes a record: the commit range since the last good build, the tasks that landed in it with their author and reviewer, and the tasks that were expected but missed. Run it from cron or launchd at the times in `[build] schedule`:

```
30 12,20 * * *  cd /path/to/project && workboard build
```

Then give each slice a verdict, on the dashboard or in the terminal:

```sh
workboard builds --latest
workboard signoff accept sign-in-with-email
workboard signoff reject sign-in-with-email --note "the link works twice"
```

A rejection queues `<task>-fix1` at top priority with your note as its brief, and counts against both the author and the reviewer of the original.

Every author and reviewer prompt states the build that slice is going for, the land cutoff, and what happens if it misses.

## Audits: from landed work to proven fixes

Review checks a branch before it lands; sign-off is one person's verdict on a build. An audit is the repeatable pass in between: several agents re-examine a built state of main, record every defect with a permanent ID, and the queue carries each defect to a fix that a later audit confirms. Run one after every few builds, and the audits form a history you can compare: how many defects each one found, how many fixes held, and how many escaped an earlier pass.

```sh
workboard audit open              # audit the latest good build (or --build <id>, or --sha <commit>)
workboard up                      # workers claim audit jobs alongside their other work
workboard audit status            # progress, live findings, decisions waiting on you
workboard audit report            # numbers for this audit, and .workboard/audits/<id>/report.md
```

**Audit jobs.** Opening an audit checks out the audited commit once, read-only, and creates jobs that any harness claims under a lease, like tasks:

| Job | One per | The agent |
|---|---|---|
| `slice` | task that landed since the last audit | checks that the build still keeps every promise in that task's brief; prefers a harness other than the author |
| `checklist` | Markdown file in `workboard/audits/` | follows your checklist: a user journey, a UX pass, a performance budget, a release check |
| `verify` | task with fixes waiting for confirmation | reproduces each fixed finding and records `verified` or `reopened` |
| `triage` | audit, once the others are finished | groups findings into root causes and proposes what not to fix |

A checklist file has the same shape as a task file. `resource:` makes jobs that name the same resource run one at a time (for measurements a busy machine would distort), `lease_min:` sets its time, and `quick: true` includes it in `workboard audit open --quick`, which otherwise only verifies fixes.

```markdown
---
id: first-run
title: A new user gets from install to a first result
resource: quiet-machine
---
1. Start from a clean profile and follow the getting-started guide exactly.
2. Time each step and note every place you had to guess.
```

**Findings.** An agent records a defect with `workboard audit file --job <job> --task <owner> --severity P0|P1|P2 --title ... --repro ... --expected ...`. It must name the task that owns the defect. With `[audit] refs_command` set, `--ref` values must also appear in that command's output for the audited commit, which lets a finding point at requirement or test IDs your project already keeps. IDs (`F-0001`) are allocated in one transaction, so any number of agents can file at once, and the same defect filed twice becomes a second sighting of one finding.

**Fixes.** Triage groups findings that share a cause into a root cause (`RC-0001`) and queues exactly one fix task for it (`fix-rc-0001`). A cause never has two fixes in flight. Fix tasks are ordinary tasks: authored, reviewed by another harness and landed. P0 fixes go ahead of audit jobs, and P1 fixes ahead of ordinary work. A finding moves to `fixed` only when a landed commit carries the trailer `Fixes: F-0001` and touches a path in `[audit] regression_paths`. It moves to `verified` only when a later audit's verify job confirms it in a build; `reopened` sends it back to triage and queues the next fix (`fix-rc-0001-r2`).

```
open -> fix-scheduled -> fixed -> verified
  |                        |
  |                        +-> reopened -> (triage again)
  +-> duplicate, wont-fix-proposed -> wont-fix (a person decides)
```

**What the report tracks across audits:** new findings, fixes verified and reopened, escapes (defects found in a slice an earlier audit passed), live findings by severity, fix tasks by status, and landed tasks that no audit has covered yet.

An agent that edits the audit checkout has its change saved as a patch in its job's evidence folder, the checkout is restored, and the job goes to another harness. Only a person turns a proposed `wont-fix` into a decision: `workboard audit decide F-0007 --wont-fix --note "..."`.

## Subscriptions and pace

Workboard reads how much of each subscription is left and when it resets:

| `usage` | Source |
|---|---|
| `claude-code` | The usage cache Claude Code keeps in `~/.claude.json` |
| `codex` | The latest rate-limit record in `~/.codex/sessions` |
| `command` | Your own `usage_command`, printing `{"windows": [{"label": "weekly", "used_pct": 40, "resets_at": "...", "window_hours": 168}]}` |
| `none` | No reading; the fleet reacts only to a quota error |

Nothing here calls a provider or reads a credential.

From each reading it works out a burn rate and a pace: `under` (allowance will expire unused), `on`, `over` (it will run out before the reset) or `reserve` (almost none left). That feeds back in two ways:

- **Claims.** A harness at reserve is refused new authoring until its reset. A harness over pace yields only while another running harness is under pace. Reviews are never refused. A reading older than three hours is shown but never acted on.
- **Prompts.** Each agent is told its remaining allowance, and an agent on an over-pace subscription is told to avoid broad exploration, never to skip guards.

The fleet never lowers total throughput on its own. When every subscription is over pace, the choice between speed now and lasting until the reset is shown to you.

Set `[usage] policy = "advise"` to keep the display and drop the refusals.

## Interventions and the dashboard

![The Workboard web console after a build: sign-off verdicts, a rejected slice turned into a fix task, and the event log](docs/images/dashboard.png)

The dashboard lists **potential interventions**: decisions that need a human, each with the command that takes it and usually a button. Examples are a subscription that will run dry, a task or audit job parked for triage, a proposed `wont-fix` finding, repeated landing failures with nothing landing since, compile slots waiting while memory sits free, an active fleet drain, finish-only mode, landing hold or operator directive, a task on its fourth attempt, work blocked behind a cancelled dependency, and critical-path work nobody has claimed.

Other controls on the page: change the number of workers per harness, cancel or requeue a task, clear an active directive, and accept or reject each slice of the latest build.

The dashboard binds to `127.0.0.1`. Every write needs a token that only the served page carries, sent in a custom header, plus a loopback `Host` header, so another site open in your browser cannot trigger an action. Do not expose the port beyond the machine.

## Commands

| Command | Does |
|---|---|
| `workboard init` | Write a starter `workboard.toml` and example task |
| `workboard sync` | Load task files into the queue |
| `workboard status [--json]` | Summary, usage, build train and interventions |
| `workboard board` | Every task, one per line |
| `workboard show <task>` | One task with its history |
| `workboard add <id> --title ...` | Queue a task without a file (`--requires`, `--team-item`, `--brief` or stdin) |
| `workboard priority <task> <n>` | Change a task's priority |
| `workboard requeue <task>` | Give a parked or cancelled task fresh attempts |
| `workboard cancel <task>` | Stop a task |
| `workboard up [--harness h] [--slots n] [--host m]` | Start workers or change how many run (locally or on a registered remote host) |
| `workboard down [--harness h] [--now] [--host m]` | Stop workers after their current task, or immediately |
| `workboard serve [--bind host:port]` | Serve the multi-machine HTTP coordinator API (`/v1/*`) |
| `workboard host add\|list\|tags\|drain\|resume\|allow-land\|deny-land\|rotate-token\|revoke` | Register, inspect, steer and revoke remote worker hosts ([docs/multi-machine.md](docs/multi-machine.md)) |
| `workboard flush` | Replay any spooled task/audit completions saved while a roaming worker was offline |
| `workboard pull-team [--item n] [--requires tags]` | Import actionable chores and validated findings (`step=fix`) from `[team_board] socket` into the coding queue |
| `workboard drain` / `workboard resume` | Stop handing out new authoring and audit jobs on every harness while reviews and landing finish the work in flight, and undo it |
| `workboard finish-only on\|off` | Hand out reviews, takeovers and landing only, never a task or audit job that has not started, and undo it |
| `workboard landing-hold on\|off` | Hold every landing so main stays at its current commit, and release it |
| `workboard directive set \| list \| clear` | Broadcast scoped instructions, pause claims, wrap up, cancel running compiles or abort leases without spending attempts |
| `workboard move-check [--json]` | Everything that would be lost moving the project to another machine; exits 1 if anything unique would be |
| `workboard move-archive [--apply]` | Snapshot dirty worktrees on a temporary index, push unique refs and stashes to `refs/archive/<date>/`, and confirm them on the remote |
| `workboard worker --harness h [--once]` | Run one worker in the foreground |
| `workboard land` | Land every reviewed task that is waiting |
| `workboard build` | Build the head of main and record its manifest |
| `workboard builds [id] [--latest]` | List builds or show one |
| `workboard signoff accept\|reject <task>` | Give a verdict on a slice of a build |
| `workboard audit open [--build id] [--sha c] [--quick]` | Open an audit of a build and create its jobs |
| `workboard audit status` | The latest audit, live findings and decisions waiting on you |
| `workboard audit jobs \| findings \| show <F-id>` | Inspect jobs and findings |
| `workboard audit file \| verify \| triage` | What audit agents run (a person may run them too) |
| `workboard audit decide <F-id> --wont-fix\|--reopen` | Decide a proposed wont-fix |
| `workboard audit requeue <job>` | Give a parked audit job another run |
| `workboard audit reconcile` | Mark findings fixed from landed trailers (also runs after every landing) |
| `workboard audit report [--audit id] [--json]` | Write the audit's report and print its numbers |
| `workboard usage [--json]` | Allowance, resets and pace per harness |
| `workboard interventions [--json]` | Decisions waiting on a human |
| `workboard events` | The event log |
| `workboard team <verb> [name=value ...]` | A shared board for a team of agents that does more than write code; see [The team board](#the-team-board) |
| `workboard team connect mbr <settings.toml> [--once] [--dry-run]` | Carry facts between the team board and Move Big Rocks; see [Connecting Move Big Rocks](#connecting-move-big-rocks) |
| `workboard dashboard` | Serve the control room page |

Lowering `--slots` never kills an agent: the extra workers finish their current task and exit. `workboard down --now` stops agents mid-task, and their tasks continue later as takeovers.

`workboard drain` is the fleet-wide pause, for example before moving to another machine. Workers keep running, but take only reviews, so every slice already authored still gets reviewed and landed. No new authoring, takeover or audit job is handed out until `workboard resume`, except a task a person claims by name. Status and the dashboard show the drain until it is lifted.

`workboard finish-only on` winds the fleet down without stranding started work. Workers still take reviews, takeovers (tasks whose last attempt failed or was abandoned, continued in their own worktree) and landing, and they take over audit jobs that already ran once. They never start a `READY` task or an audit job that has not run: such a claim returns `finish_only`. A task a person claims by name still starts. `workboard finish-only off` lifts it.

`workboard landing-hold on` freezes main. While it is on, the landing step returns `landing_hold_all` at once and touches neither the queue nor git: reviewed tasks wait in `LANDING` with their branches as they are, and authoring and review carry on. A release workflow that builds from main and checks at publish time that its commit is still main's tip turns the hold on before it builds and off after it publishes. `workboard landing-hold off` releases it, and the waiting tasks land on the next landing pass or `workboard land`.

Both switches live in `workboard.db`, record an event when they change, and show in status, the dashboard and as interventions until they are off.

`workboard directive` reaches running agents and shims when you need finer control than a full drain:

```sh
workboard directive set --mode cancel_builds --message "Free memory now"
workboard directive set --mode wrap_up --message "Finish current checks, write notes and stop"
workboard directive set --mode instruction --role review --harness codex --message "Focus on FFI boundary safety"
workboard directive set --mode abort_leases --task "export-*" --message "Hold export work"
workboard directive list
workboard directive clear --all
```

`instruction` adds your note to matching prompts and prints it once on stderr at the next compile boundary. `pause_claims` holds matching claims. `wrap_up` holds claims and refuses new heavy compiles with your message on stderr so mid-turn agents wrap up cleanly (add `--kill-builds` to stop running compiles too). `cancel_builds` sends `SIGTERM` to matching tracked compiles and refuses new ones while active. `abort_leases` ends matching active leases at the next heartbeat without spending an attempt. Every mode can be narrowed with `--harness <name>`, `--role author|review|audit|interactive`, `--task <id-or-glob>` and `--ttl-min <minutes>`.

## Where state lives

| Path | Content |
|---|---|
| `workboard.toml` | Configuration, committed with the project |
| `workboard/tasks/*.md` | Task definitions, committed with the project |
| `.workboard/workboard.db` | Queue, attempts, events, audits, directives, fleet switches (drain, finish-only, landing hold) and worker registry |
| `.workboard/handoffs/<task>/` | Rendered prompts, takeover notes, review verdict |
| `.workboard/logs/` | Agent, landing, build and worker output |
| `.workboard/builds/` | Build records and sign-off verdicts |
| `.workboard/compile/` | Compile queue slot locks, shims, `events.jsonl`, `affinity.json` and optional `worktrees/slot-<n>` warm checkouts |
| `workboard/audits/*.md` | Audit checklists, committed with the project |
| `.workboard/audits/<audit>/` | Per job: brief, prompts, evidence, result; per audit: `report.md`, `summary.json`, `findings.jsonl` |
| `.worktrees/_audit-<audit>/` | The read-only checkout of the audited commit |
| `.worktrees/<task>/` | One checkout per open task |

`.workboard/` and `.worktrees/` are local and belong in `.gitignore`.

## Interactive jobs and session messages

Use a distinct session name for each terminal or agent that needs to report
its work, even when it has no task lease.

```sh
workboard run --session studio --harness codex -- cargo test --locked --lib
workboard jobs --session studio --active
workboard jobs --session studio --json
```

Run commands in the foreground. Workboard records the host, session, harness,
optional `--task`, working directory, Git commit, arguments, PID, and exit code.
Nested `workboard run` calls inherit the session and link to their parent job.
Use `--cwd` to select a different working directory. A missing exit with an
expired heartbeat appears as `unknown`. Commands launched outside the wrapper
are visible only to any separate instrumentation they use, such as the compile
queue.

Common credential flags are redacted. Use `--private` whenever arguments
contain sensitive values in any other form. Command output still goes to the
terminal and is not stored by this wrapper.

```sh
workboard message send studio "Finish your current check and leave a handoff."
workboard message inbox studio
workboard message ack studio <message-id>
workboard message inbox studio --all
```

A session is registered on its first managed command. Messages are durable
local text. Reading the inbox leaves messages pending until the session
explicitly acknowledges them. Agents can poll their inbox between commands.
The existing directives still provide live operator controls.

An integrating tool can set `WORKBOARD_ACTIVITY_STATE` to a separate local
state directory for these three commands. This uses its own database and
does not require a `workboard.toml` for them.

## The team board

The queue above moves code. A team that also watches a service, answers customers or reads numbers needs something else: to see who is doing what, to agree on what to tell the person they work for, and to act on what that person says. `workboard team` is that board. It is separate from the coding queue and shares no tables with it.

One server owns the database. Members reach it through a Unix socket, and the kernel tells the server which account is calling, so a member cannot write as another member or as you. Give each member its own operating-system account.

```toml
# team.toml
[team]
person = "adrian"                      # you; never a member
person_uid = 1000                      # optional: your own OS account, for direct CLI/SSH/MCP access
db = "/var/lib/team/board.db"
socket = "/run/team/board.sock"
lease_minutes = 60                     # work with no note for this long returns to the team
review_minutes = 10                    # how long an update waits for a second member
daily_updates = 6                      # ordinary updates a day; urgent ones have hourly_urgent (4)
connector_quiet_minutes = 15           # a connector silent for this long is named on the board

[team.members]
watch = { uid = 2001, outside = true }  # may read text written by strangers
fix   = { uid = 2002 }
desk  = { uid = 2003, checks = false }  # a script: shares ordinary work, never checks a finding
gate  = { uid = 2009, relay = true }    # your chat bridge: passes messages, takes no part
mbr   = { uid = 2010, connector = "mbr" }  # carries facts to and from an outside record, takes no part

[[team.duties]]                          # what somebody has to look at again and again; see "Duties and gaps"
key = "site-works"                       # its name in this file; never change it
title = "Does the site work for people now?"
what = "Open the health figures and the home page."
owner = "watch"
standin = "fix"
hours = 14                               # how long it may go without anybody looking
```

```sh
workboard team serve team.toml
export WORKBOARD_TEAM_SOCKET=/run/team/board.sock
workboard team start                                    # first call of every run
workboard team take item=4 next="read the logs since 14:03"
workboard team finish read_up_to=118                    # last call of every run
```

| To | Members use |
|---|---|
| Share work | `add`, `take`, `note`, `hand`, `done`. One owner at a time. `done` needs evidence. `hand` names who and what they need to do, and also passes on what was offered to you or to nobody. Anybody may add a `note` to open work; its next step and lease stay with the owner |
| Report a problem and see it through | `add kind=finding`, then another member uses `validate` or `refute`; after the fix (`take`, `done`), a member other than the fixer uses `confirm` or `reopen` |
| Ask you to choose | `ask item= question= options="Go back \| Wait"`. The item waits for your answer. A second question must say why it is a different decision |
| Tell you something | `draft`, then another member uses `agree` or `object`. The author may `revise` or `withdraw` |
| Look after what comes back | `did duty= saw=` when they looked, `cannot duty= because=` when they cannot. `propose`, `accept` and `decline` change who does what |
| Answer you | `pick`, then `respond how=answer`, `do`, `rule` or `disagree` |
| Carry facts to and from a record kept elsewhere | Only a connector: `add ref=<prefix>:...`, `outside_note`, `outside_close`, `outside_log`. See [Connectors](#connectors) |

**A finding passes two four-eyes checks.** A problem a member finds is an item of kind `finding`. It needs evidence in `details` and, in `impact`, what a user sees or loses. The board holds it to four steps and decides who may do each from the account at the socket, never from a name in the request:

1. **Found.** The member who adds it is its finder.
2. **Validated.** A member other than the finder checks it at the source, then either writes what the fix has to do (`validate`) or closes it as not a problem (`refute`). Until then nothing is built on it: `done` is refused, and the finder cannot `take` it.
3. **Fixed.** A member takes it and builds from the spec. `done` does not close a finding. It records who fixed it and offers it to the finder, or to the validator when the finder built the fix.
4. **Confirmed.** A member other than the one who fixed it looks where the problem was seen and uses `confirm`, which closes it, or `reopen`, which returns it to the fixer with what is still wrong.

```sh
workboard team add kind=finding title="A saved garden is empty after a restart" details="3 of 3 tries on build 412; steps in case 88" impact="the garden they drew is gone"
workboard team validate item=7 checked="same steps on build 412: the garden is empty" spec="a saved garden is there after a restart; test_restore_after_restart proves it; drafts stay on the phone" to=fix
workboard team refute item=7 reason="build 412 was a test build with an empty database"
workboard team take item=7 next="write the failing test"
workboard team done item=7 evidence="commit abc123; test_restore_after_restart passes"
workboard team confirm item=7 seen="build 413: the garden is there after 3 restarts"
workboard team reopen item=7 seen="build 413: still empty after the second restart"
```

One member cannot fill both sides of either check under any verb: a finding cannot be taken by, handed to or offered to the member who may not do its next step. `start` and `board` show each finding's step in plain words, such as "finding, waiting for a check by someone other than watch", "validated by care, to fix" and "fixed by fix, waiting for confirmation by someone other than fix". A finding that waits for a second member and was offered to nobody is listed at once, under `nobody_has_these`, for every member who may do that step. One that was offered to a member is listed for the others after `unowned_minutes` (30), like any work nobody picked up.

**Some members never check.** A member account that is a script, such as a mail desk or a release tool, is not a second pair of eyes. Give it `checks = false`. It still adds, takes, notes, hands over and closes ordinary work. It may report a finding, and it may build a fix from a spec. `validate`, `refute`, `confirm` and `reopen` are refused for it. It cannot take a finding that waits for a check or a confirmation, and such a finding is never offered to it, handed to it or listed for it. Its own finding still needs a check by a member who may check. When it found the problem, the fix is offered to the validator for confirmation, or to nobody when the validator built the fix. The relay and connectors never check, whatever their settings say, and nothing outside the board closes a finding: when a connector reports that the record a finding is linked to was closed, the finding gets one line of news and keeps both checks. A team in which fewer than two members may check is refused when its settings are loaded, because a finding could never pass.

**Updates are agreed before you see them.** A draft is posted when a second member has checked it. An objection holds it until the author revises it. If they still disagree when `review_minutes` runs out, you get the update with the objection beside it. `urgent=yes` posts at once, marked as unchecked, and the check follows as a second message.

**An incident or a gap that nobody has is shown to everyone at once.** One that was offered to a member and left alone is shown to the others after `incident_minutes` (10). A question that waits a day (`remind_hours`) is repeated once, and `unask question= reason=` takes one back.

**What you say has an effect.** One member answers; if you addressed someone, that member goes first. A request becomes an item with an owner. Messages are short (`message_length`, 400 characters). A correction becomes a rule that every member reads at the start of every run until you drop it. A member may disagree with you once on a subject, with a reason, and then does what you decided.

The relay uses `heard`, `answered`, `pause`, `drop_rule`, `drop_duty`, `outbox`, `sent` and `log`. When `person_uid` is set in `[team]` (an OS account distinct from every member), your own account—locally or from another machine over `WORKBOARD_TEAM_SOCKET=ssh://host/run/team/board.sock`—may also call `pulse`, `board`, `history`, `heard` (`say`), `answered` (`answer`), `working`, `note`, `add` (for non-finding work), `pause`, `drop_rule`, `drop_duty` and `log`, and `workboard team mcp` exposes those operations over stdio MCP for interactive coding agents on your laptop. `working key=<slug> summary="..." [status=working|staged|landed|done] [branch=...] [paths=...] [item=N] [eta=...]` announces active coding or upcoming deployments in `active_work` so every operational member sees what is in flight or just shipped without disrupting four-eyes checks or draining the relay's `outbox`. An answer recorded here is direction, not authority: anything that needs your approval must check it where the credential is held. Posts containing an email address, full postcode, phone number or credential are refused, which catches mistakes, not a determined leak. The log is append-only and chained; `workboard team verify-log team.toml` checks it, and a copy kept elsewhere is what proves nobody rewrote the whole of it.

### Following an incident across shifts

Run `workboard team history item=42` before taking over. It returns the item, source reference, next step, evidence, recent questions and messages with delivery times, and the last 50 actions newest first. Pass the returned `before=N` for older actions. Outside text stays out. Use `note item=42 text="..." next="..."` for a checkpoint. Only the holder changes the next step. A member with `watch_incidents = true` sees new incidents and outside news under `waiting_on_you.incident_changes` even on another member's shift. Holders see their own changes. Each entry gives the item and latest event id.

Use `draft item=42 text="..." evidence="..."` for an incident update. The relay can group updates, corrections and decisions by the outbox's board identity and each post's item. The ordinary daily limit applies separately to each incident. A repeated identical incident draft is refused for a day. Urgent messages still share the hourly limit across the team.

Set `briefing_at = "08:30"` and `briefing_timezone = "Europe/Amsterdam"` under `[team]` for one daily briefing. UTC is the default zone. Routine drafts go into that briefing. Only the latest checked, unopposed contribution per member from the last 25 hours is eligible. The board shows incident and decision counts, flags quiet connectors and never infers health from silence. An urgent message, incident update, correction or question still goes directly to the relay. Positive checks on urgent posts stay in the log. On restart only the latest briefing is offered for delivery. Omit `briefing_at` to keep individual delivery.

### Duties and gaps

An item is one piece of work and ends. A duty comes back: somebody looks at it at least every `hours` hours and says what they saw. The duties are in the settings, each with an owner and a stand-in who is another member. `start` gives every member its own duties with the time each is due, the list of who does what, and under `duties_due` what it has to look at now.

```sh
workboard team did duty=1 saw="health is good; the home page opens in 1 second; 412 products in the shop"
workboard team cannot duty=1 because="the tool refuses my key"
workboard team add kind=gap title="Nobody reads the store reviews"
workboard team propose title="Is the website right on a phone?" what="Open the home page as a phone sees it." owner=fix standin=growth hours=26 why="The posters send people there and nobody looked."
workboard team accept duty=9
```

**A gap becomes somebody's work.** There are three ways the board notices one:

1. **Nobody looked.** The stand-in gets the duty when it is `standin_hours` (3) late, or at once when the owner is known to be away. When it is twice as late, the board adds an item of kind `gap` for everyone. Whoever takes that item may do the duty, and `did` closes it.
2. **A member cannot do it.** `cannot` makes a gap for the other of the two. When that one cannot either, it is for everyone.
3. **No duty covers it.** A member who sees work that belongs to nobody adds an item of kind `gap`.

A gap is solved by doing the work, by a better division (`propose replaces=<duty>`), or by asking you.

**The team may change who does what, but no member does it alone.** A proposal counts from the yes of its new owner, or of its stand-in when the owner proposed it. If that member says nothing for `unowned_minutes`, a colleague may accept, and then gets that part. You get one line for each change. A new division keeps the history of the old one and survives a restart. It gives way when you change that duty in the settings. The team cannot end a duty: only you can, through the relay (`drop_duty`) or by taking it out of the settings.

**A member that stopped is missed.** A member whose program cannot run says nothing by itself. The program that starts it calls `start` to ask what waits, `finish` after a run that ended well, and `failed why=` after one that did not. A member that has failed for `stuck_minutes` (60), or has not called for `silent_minutes` (30), becomes an incident for a colleague who can work, and its duties go to their stand-ins. The incident closes by itself when the member works again. When nobody can work, the board tells you so itself, once.

Time in which the team was paused, or the board was not running, does not count as nobody looking. A duty makes no gap before its owner or its stand-in has worked at least once, so a team that is still being set up stays quiet. Duties are for members who may check: a script, the relay and a connector have none.

### Connectors

A connector is an account that carries facts between the board and a record kept elsewhere, such as incidents and customer cases. It is a member entry with `connector = "<prefix>"`. The prefix is a short lower-case word, and two connectors cannot share one. A connector is not a worker. Nothing can be offered or handed to it, it is never one of the two members of a four-eyes check, and it is not the relay. Every verb except these four is refused for it:

| Verb | Does |
|---|---|
| `add kind= title= ref=<prefix>:... [details=] [outside=] [to=] [again=yes]` | Brings a record in as an item. The ref is required and starts with the connector's own prefix. `kind=finding` is refused: a member who sees a problem in a record adds the finding. A record whose item was closed is refused unless the connector says `again=yes`, which it does when the record came back. The board remembers this, also when the connector lost its own memory |
| `outside_note ref= text= [outside=]` | Adds news from the record to the log of the open item with that ref. It changes nothing else on the item: not its owner, state, next step, lease or any four-eyes fact. `item=<number>` in place of `ref=` names one exact item, open or closed |
| `outside_close ref= reason=` | The party that owns the record closed it, so the open item closes with `reason` as its evidence, whoever holds it. A finding does not close: the board adds the closure to its log as news and answers `kept` |
| `outside_log [after=<log id>]` | What members did with the items whose ref starts with the connector's prefix, oldest first and at most 200 at a time, with each item's ref, kind and state and, for a finding, its step and facts. It also lists which of those items are open, and gives the board's own name. It never returns text from outside, the connector's own entries, or anything about an item of another prefix or without a ref |

Three rules follow.

- **News is not a check.** `outside_note` cannot move a finding. A signal that recovered is a note on the item, and a second member still has to validate, confirm or refute it.
- **Whoever owns the record outranks the board on ordinary work.** `outside_close` closes the item as closed outside, and `board` and `start` say so in words: "closed outside (mbr)". A question that waited on the item is withdrawn, and you get one line saying that it needs no answer.
- **Nothing outside the board closes a finding.** `outside_close` on a finding changes nothing on it. The log gets one line, "Its record was closed outside; the finding keeps its checks.", with the reason, and the finding still needs its check and its confirmation by a second member, or a refutation. Four-eyes never depends on what another system says.
- **A member may link an item of their own to a record** by giving it a ref with the connector's prefix, for example a finding with `ref=mbr:case:...`. The connector then carries news for it as for any other item, and closure too unless it is a finding. One open item per ref still holds.

Text a stranger wrote goes in `outside=`. It is stored apart and withheld from members without `outside = true`, as it is for any item.

A pause does not stop a connector. Facts still come in while the team is paused, and the members read them when you resume. A connector has its own hourly limit, `connector_hourly_writes` (600), so one that loops is stopped. Reading `outside_log` is never limited.

Why 600: the Move Big Rocks connector, with its defaults, makes one round a minute, so 60 an hour, and adds at most 5 items a round (`max_new`), so at most 300 an hour. Everything else it writes is about an item that is already there: in one round at most one line of news or one close for an item, a line when its alerts change, and one line when the team closed it. Records change far less often than once a round, so room for one such line for every item it can add, 300 more, keeps a healthy connector clear of the limit. A connector that repeats itself is still stopped: one that writes 20 lines in every round after 30 rounds, and one that writes 50 after 12. A connector that reaches the limit loses nothing. The board refuses, its round fails, and it says the same again later. If you raise `max_new` or lower `poll_seconds`, set the limit to at least twice `max_new` times the rounds in an hour.

The board's own housekeeping (posting agreed updates, freeing work nobody moves) runs on a connector's call as on any other, and does nothing in the connector's name.

**A connector that stops is visible.** The board records when each connector last made a call it accepted. `start` and `board` return `quiet_connectors`: one sentence for each connector that has not called for `connector_quiet_minutes` (15), or that has never called since the board first saw it under its prefix. That first time is kept in the database, so restarting the board does not hide a connector that never started. A refused call is not a sign of life.

### Connecting Move Big Rocks

`workboard team connect mbr <settings.toml>` runs a connector between the board and one Move Big Rocks workspace. It is optional, and the board works unchanged without it. It is a separate process under its own account. That account is the board's connector member, and it is the only place the Move Big Rocks credential lives.

The two sides are not equal. Move Big Rocks owns the incident, the issue or the case, the text customers and applications wrote, whether a signal fires, and the resolve, which a person approves there. The board owns who works on it, the next step, the four-eyes checks, the fix spec and the evidence.

| Direction | What happens there | What the connector does here |
|---|---|---|
| In | An incident, an issue or a case is new, or came back | Adds one board item with ref `mbr:incident:<id>`, `mbr:issue:<id>` or `mbr:case:<id>` |
| In | Its signal, status or severity changed while its item is open | Adds news to the item with `outside_note`. Nothing else on the item changes |
| In | It was resolved or closed there by a person | Closes the open item with `outside_close`, recorded as closed outside. A finding stays open and gets the closure as news, once |
| Out | A member took a step on a linked item | Writes one internal note on the case: who did what, on which item, their words, and the finding's step |
| Out | A linked item was closed by the team | Proposes to resolve the case, with the closing evidence as the reason. A person approves it in Move Big Rocks |

Three rules hold whatever the settings say.

1. **Move Big Rocks never moves a finding through a four-eyes step.** A signal that recovered is news on the item. A second member still has to confirm.
2. **The board never resolves a case and never answers a customer.** The connector writes internal notes and proposes. It never approves, replies, assigns or sets a status.
3. **A person outranks both on ordinary work, and nobody outside the board closes a finding.** When the case is resolved or closed in Move Big Rocks, the open item closes as closed outside. A finding linked to that case is told once and keeps its two checks.

```toml
# /etc/team-mbr/mbr.toml
[mbr]
command = "mbr"                            # the Move Big Rocks command-line tool, on PATH or as a full path
url = "https://api.mbr.example.com"
workspace = "00000000-0000-4000-8000-000000000000"
token_file = "/etc/team-mbr/token"         # mode 600, owned by the connector's account
state = "/var/lib/team-mbr/state.json"     # the connector's memory; its folder also holds short-lived input files
socket = "/run/team/board.sock"
poll_seconds = 60
max_new = 5                                # new items a round: what fires first, then the most severe, then the oldest
write_back = ["take", "validate", "refute", "fixed", "confirm", "reopen", "done"]
propose_resolve = true
timeout_seconds = 30                       # for each call of the mbr tool

[mbr.incidents]                            # each becomes an item of kind incident
environments = ["production"]
to = "watch"                               # the member new items are offered to; leave out to offer them to nobody

[mbr.issues]                               # each becomes an item of kind incident
levels = ["error", "fatal"]
to = "watch"

[mbr.cases]                                # each becomes an item of kind support
statuses = ["new", "open"]
to = "care"
```

Leave a table out and that kind is not read. `write_back` may also name `add`, `note`, `hand` and `ask`.

**What comes in.** A record becomes an item when it is active, no open item has its ref, and it is new or came back. An incident is over only when its case is resolved or closed and its signal has explicitly recovered; until then it is active. So a signal that fires on a resolved case comes in, its item stays open while the signal fires, and the item closes from outside when the signal has recovered and the case is still resolved or closed. A case is active in one of `statuses`. An issue is active while it is unresolved at one of `levels`. A record came back when the signal of an incident fires again after it recovered or was unknown, when the case of an incident is open again after it was resolved or closed, when a case is back in one of `statuses`, or when an issue is unresolved again at one of `levels`. A record whose item the team closed is not raised again while it stays as it was. The board holds that too: it refuses a second item for a closed one unless the connector says the record came back, so a lost state file does not bring closed work back. The connector acts on the signal, status, severity and changes to the safe alert list. A new revision or a later time of change is not news, so its own notes never come back as changes.

- At most `max_new` new items come in each round, in this order: a signal that fires first, then the most severe, then the oldest. The rest wait for the next round.
- An incident item says which alerts it is about, because members hold no Move Big Rocks credential and the item is all they have. Before an incident comes in, the connector reads it once more and takes the names of its alerts: at most 12, each once, what fires first, then by name. The title records the initial signal and up to three names that were firing at intake. For example, `Incident: production api, initially firing: DiskFull, QueueDepth`. The details identify the peak severity recorded by Move Big Rocks. Check the latest history for what still fires, since a critical alert may already have recovered. The details list every kept name with its status: `Alerts: DiskFull is firing, QueueDepth is firing, WorkerDown is resolved, and 2 more.` Only the name and the status of an alert are kept, and a name only when it is a plain word. Its fingerprint, labels, annotations and any other text are never kept.
- An incident is never held back for its alert names. When they cannot be read, the item comes in at once and its details say so. A later round reads them and adds them once, as news. Every fifth round the connector rechecks firing incidents within its read limit and adds changed alert names or statuses to the same item. When the signal of an open incident goes to firing, the news names the alerts that fire now, or goes without names when they cannot be read.
- These reads share the 40 single records a round may read. What did not get its turn waits for the next round, and after one alert read fails the others of that round wait too.
- On the first run the unresolved issues that are already there become one item of kind `chore` with ref `mbr:issues:backlog` and a count for each level. From then on a new issue comes in on its own.
- A canary incident never comes in. The case that belongs to an incident comes in with its incident, not a second time.
- A member may link an item of their own, for example a finding with `ref=mbr:case:<id>`. The connector then carries news and notes for it, and closure when it is not a finding. When the team closes a finding whose case is already resolved or closed, the note is written and nothing is proposed.
- Closure comes only from a status the connector read: resolved or closed, for an issue resolved, and for an incident only when its signal has explicitly recovered. A record that is missing from a list is read on its own before anything is concluded. One that Move Big Rocks no longer shows closes nothing; the item gets one line saying so.
- A list of which a page failed is not used at all in that round. Incidents, issues and cases fail apart.

**What reaches the board as text.** Titles and details are built from structured fields only, each through a short list of allowed characters and a length limit, for example `Incident: production api, critical, firing: DiskFull`. An alert name is shown whole or not at all: one that is not a plain word, or that looks like an address, a number or a credential, is only counted. What a stranger wrote, such as the subject and description of a case or the title of an issue, goes only into `outside=`, which the board keeps apart and shows only to members with `outside = true`. Email addresses, phone numbers, full postcodes and credentials are masked in it first. The contact and the assignee of a case never reach the board. When Move Big Rocks fails, the board gets a short code and never the words of the other side.

**What goes out.** For each step named in `write_back` on an item linked to an incident or a case, the connector writes one note on the case. Each write is prepared and then proposed with the key `workboard-<board>-<log entry>`, where `<board>` is the board's own name, so the same step is never written twice. A note is cut at 8192 bytes with a line that says so. When `done` closes an ordinary item, or `confirm` or `refute` closes a finding, it also proposes `case.resolve` under the key `workboard-<board>-<log entry>-resolve`, and says so on the item. When the signal still fires, the reason says that too. It never proposes to resolve a case whose own status is already resolved or closed: the note is written and nothing else. The connector moves on in the board's log only when a write is known to be there. After a timeout or a lost answer it sends the same proposal again in the next round, word for word and under the same key. When Move Big Rocks refuses a write for good, the item gets a line that says so and the connector moves on. Items linked to an issue are passed over, because an issue has no case to write on.

**Running it.** Give the connector an account of its own and make it a connector member of the board:

```toml
# team.toml
[team.members]
mbr = { uid = 2010, connector = "mbr" }
```

```ini
# /etc/systemd/system/team-mbr.service
[Service]
User=team-mbr
StateDirectory=team-mbr
StateDirectoryMode=0700
ExecStart=/usr/local/bin/workboard team connect mbr /etc/team-mbr/mbr.toml
Restart=on-failure
RestartPreventExitStatus=2
```

Exit code 2 means the settings, the credential file or the state file cannot be used, so a restart would not help. The account must be allowed to open the board's socket, like every other member.

The token file must be a plain file with mode 600 that belongs to that account, or the connector does not start. It names the file and never shows what is in it. The token reaches the `mbr` tool only as `MBR_TOKEN` in the environment of each call, next to `MBR_URL` and `MBR_WORKSPACE_ID`. It is never on a command line, in the state file, in the output or on the board. The file is read again each round, so a new token needs no restart. What is proposed goes through a file of mode 600 in the folder of the state file, removed after the call.

In Move Big Rocks, the agent the token belongs to needs to read incidents, issues and cases, and `case:write` for notes and proposals. Do not give it permission to reply to customers or to approve operations. The connector never asks for either, and without the permission a mistake cannot do it.

- `--once` runs one round and exits with 0 when it worked and with 1 when it did not.
- `--dry-run` reads Move Big Rocks and prints, as JSON, what a round would add, note and close, and any write that is still waiting. An incident it would add is shown with its alert names in the title, which it reads as a round does. It does not ask the board, write to Move Big Rocks or touch the state file. It works from what the last real round knew of the board, so it cannot show what members did since. It does not know the kind of an item either, so a finding it lists under `close` would only be told and stay open. It exits with 1 when a read failed.

**When it stops or fails.** A failed round never ends the connector. It prints one line for each round, such as `mbr connector: failed (auth), added 0, noted 0, closed 0, wrote 0`, with one of six codes: `auth`, `unreachable`, `unsupported`, `contract`, `board` or `other`. After a refused credential, or after three failed rounds in a row, it adds one board item of kind `incident` with ref `mbr:connector:down` and the code. When a round works again it adds a line to that item. A member closes it. If the connector cannot reach the board at all, or is not running, the board says so itself in `quiet_connectors`. The connector refuses to start, with exit code 2 and a sentence that says why, only when its settings, its credential file or its state file cannot be used, or when another connector already holds the same state file. `SIGTERM` stops it after the round that is under way.

The state file is the connector's memory: the board's name and the connector's prefix, its place in the board's log (`cursor`), what it last saw of each record (`seen`: its status, signal, severity and case, whether its item was told the alert names (`named`), and which finding the board kept open when it was told of a closure (`kept`)), whether the first issues were counted (`baselined`), a write that is under way (`writing`), the count of failed rounds, the code of an outage it reported (`down`), the refs that had an open item (`open`) and a round counter (`turn`). Keep it. Without it the connector reads the board's log from the start. Move Big Rocks then refuses each write it already has under its key, so nothing is written twice, but it takes a while.

**What it does not do.** It does not reply to customers. It does not approve, cancel or carry out an operation. It does not assign cases or set their status. It does not write to issues or incidents. It does not raise an unchanged record again. It asks on a timer; Move Big Rocks does not push to it. It reads one workspace. It keeps nothing of an alert but its name and its status.

**What was checked against a real Move Big Rocks.** The tests run against a stand-in for the `mbr` tool. Beyond them, the connector was run once against a real workspace with the real tool. That workspace had more active incidents than `max_new`, a backlog of unresolved issues, and no case that stands on its own. The run was made before alert names, the order of new items and the rule for a signal that fires on a resolved case were added.

- A dry run of one round exits with 0. The tool accepts every flag the connector used: `--limit 100`, `--after`, `--offset`, `--status`, `--level`, `--environment`, and `--thread-limit 1 --attachment-limit 1`. Every incident carries a true or false `canary`.
- With a real board server on a Unix socket and the connector as a child process, the first round added five incidents and the backlog item and left two incidents for the next round, as `max_new` says. A member's note on an incident item was written to the case of that incident as one internal note, and the case thread then held it once. The round after that wrote nothing.
- A replay does not write twice. With the cursor and `writing` reset in the state file, the connector met the same log entry again. It wrote nothing, the thread still held the note once, and the cursor moved past the entry.
- `operations prepare` for `case.resolve` on the case of an incident answers with `requires_approval` and one revision. It was not proposed.

Not checked against a real one: a `case.resolve` proposal, a case that is not the case of an incident, and what Move Big Rocks does when a signal fires again after its case was resolved. The same holds for what was added after that run: reading alert names with `incidents show`, whose answer was seen to carry `evidence.signals.items` with an `alertName` and a `status` each, the order of new items, and a signal that fires on a resolved case. Those are held by the tests against the stand-in only.

## Moving to another machine

Run the delivery queue on one host at a time. Use the source host for steps 1–4.

1. Run `workboard drain` and inspect `workboard status`. Let active authors, reviewers and landings finish. For each `NEEDS_TAKEOVER` task, record the branch, worktree and next action so its successor can resume.
2. Run `workboard jobs --active`. Wait for jobs marked `starting` or `running`. For an `unknown` job, check the process on its recorded host and the command’s result. A stale heartbeat alone cannot establish that the job finished. Check any builds started outside `workboard run` with their own runner. If an integration sets `WORKBOARD_ACTIVITY_STATE`, run the jobs check with that same setting. `move-check` reads only the project database.
3. Stop the workers with `workboard down` and wait for them to exit. Fetch the configured Git remote and run `workboard move-check`. Inspect unique refs, stashes, detached commits, dirty worktrees and tasks in flight. Preview `workboard move-archive`, then use `workboard move-archive --apply` to publish the intended recovery refs. Check the confirmed commits and any skipped files against the inventory. Give any unique detached commit a branch before archiving it. Archiving leaves the source worktrees intact, so a dirty tree can still appear in the next check.
4. Preserve the local state listed by `move-check` after closing processes that write to it. The database holds queue history, jobs and inboxes. Handoffs, builds and audits also have evidence files. Include any separate activity state directory if its job and message history should travel. Keep the source available until the destination is verified.
5. On the destination, clone the repository, install the project toolchain and agent CLIs, and sign in. Restore the saved state. List archived refs with `git ls-remote origin 'refs/archive/<date>/*'`, substituting the archive date and configured remote. Fetch the exact ref for each unfinished task, verify its commit against the handoff and restore its worktree. Run `workboard sync` and inspect `workboard status` before `workboard resume` and `workboard up`.

[docs/multi-machine.md](docs/multi-machine.md) covers running workers on several machines at once—over zero-port `ssh://` or `http(s)://` per-host tokens on a LAN, over Tailscale/WireGuard, or behind an HTTPS reverse proxy—including `refs/workboard/*` code handoff, zero-loss dirty WIP takeovers, capability `tags`/`requires`, delegated platform landings, per-account pacing and `[team_board]` operational sync.

## Limits

- Two harnesses on one machine signed in to the same subscription see the same local allowance unless they share an `account` label (`[harness.<name>] account = "..."`).
- The reviewer reads the branch as authored; the commit that lands is that branch rebased and guarded again.
- A failed build lists the tasks landed since the last good one. It does not bisect them.

## Tests

```sh
python3 -m unittest discover -s tests -t .
```

The suite drives the real worker loop against temporary git repositories with a stand-in agent, and the Move Big Rocks connector against a real board server with a stand-in `mbr` tool, so it needs git and no network.

## Contributing and security

See [CONTRIBUTING.md](CONTRIBUTING.md) for how to propose changes, and [SECURITY.md](SECURITY.md) for the threat model and how to report a vulnerability.

## Licence

MIT. See [LICENSE](LICENSE).
