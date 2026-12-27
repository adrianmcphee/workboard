# Changelog

## Unreleased

- `workboard team`: a shared board for a team of agents that does more than write code. A Unix-socket server identifies each member by its operating-system account. Work items have one owner, a next step and a lease; updates to the person are checked by a second member before they are posted; feedback becomes an answer, work, a standing rule or one reasoned disagreement. Limits, a pause and an append-only chained log are built in.
- Team board findings pass two four-eyes checks, enforced from the account at the socket. A member adds an item of kind `finding` with evidence in `details` and what a user sees or loses in `impact`. A member other than the finder uses `validate item= checked= spec= [to=]` or `refute item= reason=`; before that, `done` is refused and the finder cannot take it. `done` on a validated finding records the fix and offers the item to the finder instead of closing it. A member other than the fixer uses `confirm item= seen=`, which closes it, or `reopen item= seen=`, which returns it to the fixer. No verb lets one member fill both sides of either check. `start` and `board` show each finding's step in plain words, and a finding that waits for a second member is listed for the members who may do that step. The facts live in a new `findings` table that an existing board database gains at the next start.
- Team board connectors: a member entry with `connector = "<prefix>"` is an account that carries facts between the board and a record kept elsewhere, and takes no part in the work. It may `add` items whose ref starts with its prefix (a record whose item was closed only with `again=yes`), add news with `outside_note ref= text= [outside=]` (which changes nothing but the log), close an item whose record was closed outside with `outside_close ref= reason=` (the item is recorded as closed outside and no four-eyes fact is filled in), and read what members did with its items with `outside_log [after=]`. Every other verb is refused, nothing can be offered or handed to it, and it is never the second member of a four-eyes check. A pause does not stop it, and it has its own limit, `connector_hourly_writes` (600). `start` and `board` return `quiet_connectors`, a sentence for each connector that has not called for `connector_quiet_minutes` (15) or has never called. The new `connectors` and `closed_outside` tables are added to an existing board database at the next start.
- Team board members that never check: a member entry with `checks = false` (a script such as a mail desk or a release tool) still shares ordinary work, but `validate`, `refute`, `confirm` and `reopen` are refused for it, and a finding is never offered to it, handed to it or listed for it for a check or a confirmation. A team in which fewer than two members may check is now refused when its settings are loaded, because a finding could never pass.

- Custom landing commands record the exact original or replayed candidate even when another push advances main. Commands that replay the candidate report both commit IDs through `WORKBOARD_LAND_RESULT`.

- `workboard run` and `workboard jobs` track foreground commands by session, including work outside a task lease. `move-check` shows jobs with no recorded exit and flags those still running.
- `workboard message send|inbox|ack` adds a durable local inbox for named sessions.

- `workboard finish-only on|off`: claims hand out reviews, takeovers and landing, and take over audit jobs that already ran, but never start a `READY` task or a never-run audit job; such a claim returns `finish_only`. A task claimed by name still starts.
- `workboard landing-hold on|off`: while held, the landing step returns `landing_hold_all` without touching the queue or git, so main stays at its commit (for example while a release workflow builds from it and checks its commit is still main's tip at publish). `workboard land` reports the hold. Both switches show in status, the dashboard and as interventions.
- Foreground builds: every author, review and audit prompt tells the agent to run each build and test in the foreground and never end its turn waiting for a background notification. Harnesses that launch Claude Code run with `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1` unless their `env` sets it.
- `workboard directive set|list|clear`: live operator directives stored in `workboard.db` (`instruction`, `pause_claims`, `wrap_up`, `cancel_builds`, `abort_leases`), scoped by harness, role (`author`, `review`, `audit`, `interactive`) and task pattern, with optional TTLs. Compile shims surface instructions and wrap-up/cancel refusals mid-turn on stderr and track active compile PIDs so `cancel_builds` stops running compiles immediately; `abort_leases` ends matching leases on the next heartbeat without spending an attempt.
- `workboard move-archive [--apply]`: the write-and-verify counterpart to `move-check`. Snapshots dirty worktrees on a scratch Git index without touching their working files or index, pushes unique local refs and stashes to `refs/archive/<date>/` without forcing, and confirms every object ID on the remote.
- `[compile.tools.<tool>] warm = true`: optional per-slot warm checkouts under `.workboard/compile/worktrees/slot-<n>`. Snapshots the caller's tree through a scratch index, checks it out in a fixed path with slot affinity, and preserves unchanged file timestamps so incremental compiler caches stay warm across task worktrees.
- Rejected-commit guard and stalled-landing intervention: a takeover author cannot send the exact commit SHA a reviewer already rejected back to review unchanged, and repeated identical `land_failed` events with no subsequent landing raise a `CRITICAL` `landing_blocked` intervention card.

- `workboard move-check`: a read-only report of everything that would be lost moving the project to another machine (refs and stashes on no remote, with landed-by-patch branches told apart from unique work, dirty worktrees, tasks in flight, and the state to copy), exiting 1 when anything unique would be. The README describes the move: drain, wait, check, stop, copy, clone.
- Prompts state the build rules once and the same way for author and reviewer: build and test only what the task touches, one heavy command at a time, acceptance commands from the brief once near the end, and a `## Commands run` record that the reviewer judges with the guards. How the author built is never a reason to fail.
- `[compile]`: an optional compile queue. Heavy invocations of the listed tools, from agents, guards, landings and builds, take one of a fixed number of OS-lock slots through PATH shims, line up first come first served, and log wait, hold and memory to `.workboard/compile/events.jsonl`. Status and the dashboard show the queue; an intervention flags long waits while memory is free.
- `workboard drain` and `workboard resume`: a fleet-wide pause. Every claim path (authoring and audit jobs) honours it, while reviews and landing finish the work in flight. Status, the dashboard data and a card show it.
- Audits: `workboard audit open` re-examines a build with claimable audit jobs (one per newly landed slice, one per checklist in `workboard/audits/`, verify jobs for fixes, and triage).
- Findings get permanent IDs in one transaction; repeats become sightings. Triage groups them into root causes with exactly one fix task each.
- A landed `Fixes: F-NNNN` trailer on a commit that touches a regression test path marks a finding fixed; only a later audit verifies it, and a reopen queues the next fix.
- Workers claim branch reviews, then audit jobs, then authoring; P0 fix tasks go first. Status, the dashboard data and interventions include audits.

## 0.1.0

First public release.

- Task queue with leases, heartbeats, takeovers and an attempt limit.
- One git worktree and branch per task; landing as rebase, guard, then a locked fast-forward push.
- Cross-harness review with a JSON verdict.
- Scheduled builds with manifests and per-slice human sign-off; a rejection queues a fix task.
- Subscription usage and pace for Claude Code, Codex and custom commands, feeding claims and prompts.
- Quota detection with cooldown that does not spend an attempt.
- Local control-room dashboard and `workboard status` with potential interventions.
