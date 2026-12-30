"""Build the text an agent receives. Task values are data: nothing here is evaluated or interpolated twice."""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
import sqlite3

from . import directives, train, usage
from .config import Config


FOREGROUND = ("Run every build and test in the foreground and wait for it in the same command. Never start one in the "
              "background and end your turn to wait for a notification: an unattended turn ends when you stop issuing "
              "commands, and a background build dies with it.")


def brief_body(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    if text.startswith("---\n"):
        _, sep, body = text[4:].partition("\n---\n")
        if sep:
            return body.strip()
    return text.strip()


def verdict_path(cfg: Config, task_id: str) -> Path:
    return cfg.handoff(task_id) / "review-verdict.json"


def takeover_path(cfg: Config, task_id: str) -> Path:
    return cfg.handoff(task_id) / "takeover.md"


def workboard_context(cfg: Config, conn: sqlite3.Connection | None, role: str, harness: str, lease_min: int,
                      now: datetime | None = None, usage_snap: dict[str, object] | None = None,
                      task_id: str | None = None) -> str:
    """The build this slice is going for and the subscription budget it spends. Empty when neither is known."""
    now = now or datetime.now()
    lines: list[str] = []
    try:
        if cfg.build_schedule:
            author = min(float(lease_min), train.author_minutes(conn, harness) if conn else train.DEFAULT_AUTHOR_MIN)
            status = "CLAIMED" if role == "author" else "REVIEWING"
            ready = train.expected_on_main(cfg, status, now.timestamp(), now, author)
            target = train.target_for(cfg, ready, now)
            if target:
                cutoff = target - timedelta(minutes=cfg.build_cutoff_min)
                later = next((b for b in train.upcoming(cfg, now, 8) if b > target), None)
                lines.append(f"- **Build you are going for:** {target.strftime('%a %d %b %H:%M')} "
                             f"(build id `{train.build_id(target)}`), made from whatever is on `{cfg.main}` at that minute.")
                lines.append(f"- **Land cutoff:** {cutoff.strftime('%H:%M')}, "
                             f"{max(0, round((cutoff - now).total_seconds() / 60.0))} minutes from now.")
                if later:
                    lines.append(f"- Missing the cutoff moves the slice to the build at {later.strftime('%a %H:%M')}. "
                                 "That is fine. Never cut scope, skip a guard or hand over half-finished work to make a build.")
    except Exception:
        pass
    try:
        snap = usage_snap or usage.snapshot(cfg)
        entry = usage.entry_for(snap, harness)
        win = usage.binding(entry)
        if entry and win and not entry.get("stale"):
            text = (f"- **Subscription budget ({harness}, {win['label']}):** {win['remaining_pct']:.0f}% left, "
                    f"resets {usage.when(win['resets_at'])}.")
            if win.get("exhausts_at"):
                text += f" At the current burn it runs out {usage.when(win['exhausts_at'])}, before the reset."
            lines.append(text)
            if entry.get("pace") in ("over", "reserve"):
                lines.append("- This subscription is ahead of its pace. Start from the files the brief names and avoid "
                             "broad exploration; do not economise on guards or tests."
                             if role == "author" else
                             "- This subscription is ahead of its pace. Keep to the diff and the code it calls; "
                             "review rigour is not what to save on.")
    except Exception:
        pass
    try:
        lines.extend(directives.prompt_lines(conn, harness=harness, role=role, task_id=task_id, now=now.timestamp()))
    except Exception:
        pass
    return ("\n## Workboard context\n" + "\n".join(lines) + "\n") if lines else ""


def _rules_blocks(cfg: Config, override: list[dict[str, str]] | None = None) -> list[str]:
    if override is not None:
        out: list[str] = []
        for item in override:
            name, body = str(item.get("name") or "rules"), str(item.get("body") or "").strip()
            if body:
                out += [f"## Project rules: `{name}`", "", body, ""]
        return out
    parts: list[str] = []
    for rules in cfg.rules:
        if rules.is_file():
            parts += [f"## Project rules: `{rules.name}`", "", rules.read_text(encoding="utf-8").strip(), ""]
    return parts


def render(cfg: Config, claim: dict[str, object], harness: str, worktree: Path,
           conn: sqlite3.Connection | None = None) -> str:
    role, task_id = str(claim["role"]), str(claim["task_id"])
    lease = int(claim["lease_min"])  # type: ignore[arg-type]
    handoff = cfg.handoff(task_id)
    inline_brief = claim.get("brief_text")
    body = str(inline_brief).strip() if isinstance(inline_brief, str) and inline_brief.strip() else brief_body(Path(str(claim["brief_path"])))
    parts = [f"<!-- workboard role={role} task={task_id} handoff={handoff} verdict={verdict_path(cfg, task_id)} -->",
             f"# Task `{task_id}`: {claim['title']}", "", body]
    guards = "\n".join(f"  - `{g}`" for g in cfg.guards) or "  - (none configured)"
    notes = handoff / "notes.md"
    queued = (" When the machine is busy a heavy command waits for a compile slot and says so: let it wait, and do not "
              "cancel and retry it.") if cfg.compile_slots > 0 and cfg.compile_tools else ""
    if role == "author":
        takeover_file = takeover_path(cfg, task_id)
        inline_takeover = str(claim.get("takeover_text") or "").strip()
        takeover_body = inline_takeover or (takeover_file.read_text(encoding="utf-8").strip() if takeover_file.is_file() else "")
        if takeover_body:
            parts += ["", "## Earlier attempts on this task",
                      "Work already exists in the worktree. Read these notes, keep what is sound and finish it.", "",
                      takeover_body]
        parts += ["", "## Working agreement", f"""- Work only in `{worktree}`, on branch `{claim['branch']}`. It was opened from `{cfg.remote_main}`.
- You have **{lease} minutes**. Commit early; a lease that ends with no commit loses the work in progress.
- Deliver the whole outcome the brief describes, with the smallest test that fails without it. No placeholders.
- Build and test only what this task touches, and run one heavy build or test command at a time.{queued} {FOREGROUND} Where the brief names a command for its acceptance, run that command once, near the end. Where the brief says how to build or test, follow the brief.
- Commit in small linear commits. Stage explicit paths. Never create a merge commit, never push, never switch branch.
- Finish with `git status` completely clean and every guard passing:
{guards}
- Write a short note on what you did and what remains to `{notes}`, ending with a `## Commands run` section: every build and test command you ran, exactly as typed, with its result. The reviewer judges your tests from it.
- Then stop. An independent reviewer checks the branch, and Workboard lands it on `{cfg.main}`."""]
    else:
        parts += ["", "## Review assignment", f"""You are the independent reviewer of the branch in `{worktree}`. You have **{lease} minutes**.
- Read `git log --stat {cfg.remote_main}..HEAD` and `git diff {cfg.remote_main}...HEAD` against the brief above and the project rules below.
- Check that the outcome is complete, that the test would fail without the change, and that nothing unrelated changed.
- Judge the tests from the guards and from the `## Commands run` section of the author's notes in `{notes}`. You may run these guards:
{guards}
- {FOREGROUND}{queued}
- Fail the branch when neither the guards nor those recorded commands show its new or changed tests passing. How the author built is never a reason to fail it.
- Do **not** modify, commit or stash anything in the worktree.
- Write your verdict as JSON to `{verdict_path(cfg, task_id)}`:
  `{{"passed": true, "summary": "..."}}` or `{{"passed": false, "defects": ["file:line what is wrong and why", "..."]}}`
- Fail the branch for a real defect you can point to. Do not fail it for style you would have chosen differently."""]
    inline_ctx = claim.get("context_text")
    parts.append(str(inline_ctx) if isinstance(inline_ctx, str) else workboard_context(cfg, conn, role, harness, lease, task_id=task_id))
    parts.extend(_rules_blocks(cfg, claim.get("rules_texts") if isinstance(claim.get("rules_texts"), list) else None))  # type: ignore[arg-type]
    return "\n".join(parts).rstrip() + "\n"


def render_audit(cfg: Config, job: dict[str, object], harness: str,
                 conn: sqlite3.Connection | None = None) -> str:
    """The text an audit agent receives: its job, how to report, and the project rules."""
    from . import audits
    job_id, evidence = str(job["job_id"]), Path(str(job["evidence"]))
    lease = int(job["lease_min"])  # type: ignore[arg-type]
    wb = audits.cli_prefix(cfg)
    result = audits.result_path(evidence)
    inline_brief = job.get("brief_text")
    brief_text = str(inline_brief).strip() if isinstance(inline_brief, str) and inline_brief.strip() else Path(str(job["brief_path"])).read_text(encoding="utf-8").strip()
    parts = [f"<!-- workboard role=audit task={job_id} handoff={evidence} verdict={result} root={cfg.root} kind={job['kind']} -->",
             f"# Audit job `{job_id}`: {job['title']}", "", brief_text, "",
             "## Audit assignment", f"""You are auditing commit `{job['sha']}`, checked out in `{job['worktree']}`. You have **{lease} minutes**.
- The checkout is read-only for you: do not modify, commit or stash anything in it. Any change is saved as a patch and undone.
- {FOREGROUND}
- Keep screenshots, logs, measurements and notes in `{evidence}`. Never fix what you find; findings become fix tasks.
- Record each defect as soon as you find it, naming the task that owns it:
  `{wb} audit file --job {job_id} --task <task id> --severity P0|P1|P2 --title "..." --repro "..." --expected "..." [--step <checklist step>] [--ref <id>]... [--reference "how comparable software behaves"] [--evidence <file>]...`
  P0 blocks core work or loses work; P1 is serious friction, a wrong result or a broken budget; P2 is polish.
  Filing a defect someone already filed adds a sighting to it, which is correct.
- See what is filed: `{wb} audit findings` (add `--untriaged` or `--json`).""" ]
    if job["kind"] == "verify":
        parts.append(f"- Record one verdict per finding: `{wb} audit verify --job {job_id} F-0000 --result verified|reopened --note \"...\" [--evidence <file>]...`")
    if job["kind"] == "triage":
        parts.append(f"""- Group a cause and queue its one fix task: `{wb} audit triage --job {job_id} --group F-0001,F-0002 --title "the root cause" [--severity P1] [--task <owner>]`
- Attach to a known cause: `{wb} audit triage --job {job_id} --group F-0003 --root-cause RC-0001`
- Duplicate or propose wont-fix: `{wb} audit triage --job {job_id} --duplicate F-0004 --note "of F-0001"`, `{wb} audit triage --job {job_id} --propose-wont-fix F-0005 --note "why"`""")
    parts.append(f"""- Finish by writing `{result}` as `{{"complete": true, "summary": "...", "checks": {{"<item>": "pass|fail|not-run"}}}}`.
  If you could not finish, write `"complete": false` with the reason; the job goes to another agent with your evidence.""")
    try:
        d_lines = list(job["directive_lines"]) if isinstance(job.get("directive_lines"), list) else directives.prompt_lines(conn, harness=harness, role="audit", task_id=job_id)  # type: ignore[arg-type]
        if d_lines:
            parts += ["", "## Workboard context", *[str(x) for x in d_lines]]
    except Exception:
        pass
    for block in _rules_blocks(cfg, job.get("rules_texts") if isinstance(job.get("rules_texts"), list) else None):  # type: ignore[arg-type]
        if block:
            parts.append(block)
        else:
            parts.append("")
    return "\n".join(parts).rstrip() + "\n"
