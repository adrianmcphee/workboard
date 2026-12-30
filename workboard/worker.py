"""The worker loop: claim, run the agent under its lease, judge the result by evidence, land."""
from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import threading
import time

from . import audits, compile_queue, coordinator, directives, gitops, harness as runner, prompt, queue, store, usage
from .config import Config

IDLE_SLEEP_S = 5.0


def log_path(cfg: Config, task_id: str, harness: str, role: str) -> Path:
    folder = cfg.state / "logs"
    folder.mkdir(parents=True, exist_ok=True)
    return folder / f"{task_id}-{role}-{harness}-{datetime.now().strftime('%Y%m%d-%H%M%S')}.log"


def target_slots(conn: sqlite3.Connection, harness: str) -> int | None:
    value = store.get_meta(conn, f"slots:{harness}")
    return int(value) if value else None


def live_slots(conn: sqlite3.Connection) -> dict[str, int]:
    out: dict[str, int] = {}
    for row in conn.execute("SELECT harness, pid FROM workers").fetchall():
        if queue.pid_alive(row["pid"]):
            out[row["harness"]] = out.get(row["harness"], 0) + 1
    return out


def format_takeover(cfg: Config, harness: str, heading: str, detail: str, worktree: Path | None) -> str:
    lines = [f"### {datetime.now().strftime('%Y-%m-%d %H:%M')} {heading} ({harness})", "", detail.strip(), ""]
    if worktree and (worktree / ".git").exists():
        log = gitops.git(worktree, "log", "--oneline", "-n", "15", f"{cfg.remote_main}..HEAD").stdout.strip()
        status = gitops.git(worktree, "status", "--short").stdout.strip()
        lines += ["Commits on the branch:", "```", log or "(none)", "```", "Uncommitted:", "```", status or "(clean)", "```", ""]
    return "\n".join(lines) + "\n"


def note_takeover(cfg: Config, task_id: str, harness: str, heading: str, detail: str, worktree: Path | None) -> str:
    """Append what the next author needs: why the last attempt ended and what it left behind."""
    note = format_takeover(cfg, harness, heading, detail, worktree)
    with open(prompt.takeover_path(cfg, task_id), "a", encoding="utf-8") as fh:
        fh.write(note)
    return note


def land_task(cfg: Config, conn: sqlite3.Connection, task_id: str, branch: str, worker: str,
              *, use_refs: bool | None = None) -> str:
    if queue.landing_held(conn):
        return "LANDING"
    row = conn.execute("SELECT candidate_sha, requires_json FROM tasks WHERE task_id=?", (task_id,)).fetchone()
    if row is None:
        return "LANDING"
    eff_refs = coordinator.uses_handoff_refs(cfg, conn) if use_refs is None else use_refs
    req = store.loads(row["requires_json"])
    if eff_refs and req and not queue.satisfies_requires(req, set(cfg.effective_tags)):
        return "LANDING"  # delegated to an authorized worker host matching `requires`
    if not queue.take_landing(conn, task_id, worker, os.getpid()):
        return "LANDING"
    log = log_path(cfg, task_id, "workboard", "land")
    candidate_sha = row["candidate_sha"]
    land_wt: Path | None = None
    try:
        if eff_refs or (candidate_sha and not (cfg.worktree(task_id) / ".git").exists()):
            land_wt = gitops.prepare_worktree(cfg, task_id, branch, role="land", candidate_sha=candidate_sha, use_refs=True)
        ok, detail = gitops.land(cfg, task_id, branch, log, candidate_sha, use_refs=eff_refs, worktree=land_wt)
    except Exception as exc:
        ok, detail = False, f"landing error: {exc}"[:400]
    if ok:
        queue.landed(conn, cfg, task_id, detail, actor=worker)
        try:
            audits.reconcile(cfg, conn)
        except Exception as exc:  # a landed slice stays landed; the next reconcile catches up
            with store.write(conn):
                store.event(conn, worker, "audit_reconcile_failed", task_id, str(exc)[:300])
        kept = gitops.retire(cfg, task_id, branch, detail, candidate_sha,
                             extra_worktree=land_wt, prune_remote_refs=eff_refs)
        if kept != "retired":
            with store.write(conn):
                store.event(conn, worker, "worktree_kept", task_id, kept)
        coordinator.team_announce(cfg, conn, task_id, "landed", f"on {cfg.main} at {detail[:12]}")
        return "DONE"
    t_note = note_takeover(cfg, task_id, "workboard", "Landing failed",
                           detail + "\nRebase onto current main keeping both intents, rerun the guards and leave the branch clean.",
                           land_wt or cfg.worktree(task_id))
    return queue.land_failed(conn, cfg, task_id, detail, takeover_note=t_note)


def land_pending(cfg: Config, conn: sqlite3.Connection, worker: str) -> dict[str, object]:
    """Land every reviewed task that is waiting. Under a landing hold, return at once without touching the queue or git."""
    if queue.landing_held(conn):
        return {"landed": 0, "reason": "landing_hold_all"}
    count = 0
    for row in conn.execute("SELECT task_id, branch FROM tasks WHERE status='LANDING' ORDER BY priority DESC, updated_at").fetchall():
        if land_task(cfg, conn, row["task_id"], row["branch"], worker) == "DONE":
            count += 1
    return {"landed": count}


class Worker:
    def __init__(self, cfg: Config, harness: str, slot: int = 1, once: bool = False):
        if harness not in cfg.harnesses:
            raise SystemExit(f"unknown harness {harness!r}; workboard.toml defines: {', '.join(cfg.harnesses) or 'none'}")
        self.cfg, self.harness, self.slot, self.once = cfg, cfg.harnesses[harness], slot, once
        self.conn = store.connect(cfg)
        self.backend = coordinator.backend_for(cfg, self.conn)
        prefix = f"{cfg.host_id}:" if self.backend.is_remote else ""
        self.id = f"{prefix}{harness}-{slot}-{os.getpid()}"
        self.stop = False
        self._aborted: dict[str, object] | None = None

    def _sleep(self, seconds: float) -> None:
        end = time.time() + seconds
        while not self.stop and time.time() < end:
            time.sleep(0.2)

    def _land_step(self) -> None:
        if not self.backend.is_remote:
            land_pending(self.cfg, self.conn, self.id)
            return
        assert isinstance(self.backend, coordinator.RemoteBackend)
        while not self.stop:
            claim = self.backend.claim_landing(self.id, os.getpid())
            if not claim.get("claimed"):
                break
            tid, branch, token = str(claim["task_id"]), str(claim["branch"]), str(claim["token"])
            cand = str(claim.get("candidate_sha") or "") or None
            log = log_path(self.cfg, tid, "workboard", "land")
            land_wt: Path | None = None
            try:
                land_wt = gitops.prepare_worktree(self.cfg, tid, branch, role="land", candidate_sha=cand, use_refs=True)
                ok, detail = gitops.land(self.cfg, tid, branch, log, cand, use_refs=True, worktree=land_wt)
            except Exception as exc:
                ok, detail = False, f"landing error: {exc}"[:400]
            if ok:
                gitops.retire(self.cfg, tid, branch, detail, cand, extra_worktree=land_wt, prune_remote_refs=False)
                self.backend.finish_landing(tid, token, ok=True, landed_sha=detail)
            else:
                t_note = note_takeover(
                    self.cfg, tid, "workboard", "Landing failed",
                    detail + "\nRebase onto current main keeping both intents, rerun the guards and leave the branch clean.",
                    land_wt,
                )
                self.backend.finish_landing(tid, token, ok=False, reason=detail, takeover_note=t_note)

    def run(self) -> int:
        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
                signal.signal(sig, lambda *_: setattr(self, "stop", True))
        self.backend.register_worker(self.id, self.harness.name, self.slot, os.getpid())
        try:
            while not self.stop:
                host_state = self.backend.sync_host(self.harness.name)
                target = host_state.get("target_slot")
                if isinstance(target, int) and self.slot > target:
                    break  # the fleet was resized down: finish cleanly instead of being killed mid-task
                if shutil.disk_usage(self.cfg.state).free / 2**30 < self.cfg.min_free_gib:
                    self._sleep(30)
                    continue
                self._land_step()
                # Branch reviews first, then audit jobs, then authoring. Audit claims step aside for urgent fixes.
                claim = self.backend.claim_task(self.harness.name, self.id, os.getpid(), review_only=True)
                if not claim["claimed"]:
                    job = self.backend.claim_audit(self.harness.name, self.id, os.getpid())
                    if job["claimed"]:
                        try:
                            self.audit(job)
                        except Exception as exc:
                            self.backend.finish_audit(str(job["job_id"]), str(job["token"]), ok=False,
                                                      reason=f"worker error: {exc}"[:400])
                        if self.once:
                            self._land_step()
                            break
                        continue
                    claim = self.backend.claim_task(self.harness.name, self.id, os.getpid(), review_only=False)
                if not claim["claimed"]:
                    if (claim["reason"] == "board_complete" and not self.backend.has_audit_work()) or self.once:
                        break
                    self._sleep(IDLE_SLEEP_S)
                    continue
                try:
                    (self.author if claim["role"] == "author" else self.review)(claim)
                except Exception as exc:
                    self._crash(claim, exc)
                if self.once:
                    self._land_step()
                    break
        finally:
            self.backend.unregister_worker(self.id)
            self.conn.close()
        return 0

    def _crash(self, claim: dict[str, object], exc: Exception) -> None:
        task_id, token, reason = str(claim["task_id"]), str(claim["token"]), f"worker error: {exc}"[:400]
        if claim["role"] == "author":
            self.backend.finish_author(task_id, token, ok=False, reason=reason)
        else:
            self.backend.finish_review(task_id, token, "incomplete", reason)

    def _queue_env(self) -> dict[str, str]:
        """Heavy build commands the agent runs go through the compile queue, when one is configured."""
        return compile_queue.env(self.cfg, self.harness.env.get("PATH"))

    def _agent_env(self, role: str, task_id: str) -> dict[str, str]:
        return {**self._queue_env(), "WORKBOARD_WORKER": self.id, "WORKBOARD_HARNESS": self.harness.name,
                "WORKBOARD_ROLE": role, "WORKBOARD_TASK": task_id}

    def _beat_task(self, task_id: str, token: str) -> bool:
        ok, aborted = self.backend.heartbeat_task(task_id, token)
        if aborted:
            self._aborted = aborted
        return ok

    def _beat_audit(self, job_id: str, token: str) -> bool:
        ok, aborted = self.backend.heartbeat_audit(job_id, token)
        if aborted:
            self._aborted = aborted
        return ok

    def _run_agent(self, claim: dict[str, object], worktree: Path, log: Path) -> int:
        task_id, token = str(claim["task_id"]), str(claim["token"])
        role = str(claim["role"])
        self._aborted = None
        prompt_file = self.cfg.handoff(task_id) / f"prompt-{role}.md"
        prompt_file.write_text(
            prompt.render(self.cfg, claim, self.harness.name, worktree, None if self.backend.is_remote else self.conn),
            encoding="utf-8",
        )
        return runner.run(
            self.harness, worktree, prompt_file, log,
            beat=lambda: self._beat_task(task_id, token),
            beat_every_s=self.cfg.heartbeat_s, deadline=time.time() + int(claim["lease_min"]) * 60.0,  # type: ignore[arg-type]
            should_stop=lambda: self.stop, extra_env=self._agent_env(role, task_id))

    def author(self, claim: dict[str, object]) -> None:
        task_id, token, branch = str(claim["task_id"]), str(claim["token"]), str(claim["branch"])
        use_refs = self.backend.use_handoff_refs()
        worktree = gitops.prepare_worktree(
            self.cfg, task_id, branch, role="author",
            candidate_sha=str(claim.get("candidate_sha") or "") or None,
            wip_sha=str(claim.get("wip_sha") or "") or None,
            use_refs=use_refs,
        )
        log = log_path(self.cfg, task_id, self.harness.name, "author")
        code = self._run_agent(claim, worktree, log)
        quota = code != 0 and runner.quota_hit(self.harness, log)
        aborted = self._aborted or (
            code == runner.STOPPED and directives.abort_directive(
                self.conn, harness=self.harness.name, role="author", task_id=task_id)
        )
        problem = ""
        if aborted:
            problem = f"stopped by operator directive {aborted['directive_id']}: {aborted['message']}"  # type: ignore[index]
        elif code == runner.STOPPED:
            problem = "the lease ended or the worker was stopped before the agent finished"
        elif code != 0:
            problem = f"the agent exited with status {code}" + (" after hitting its usage limit" if quota else "")
        elif gitops.dirty(worktree):
            problem = "the agent left uncommitted changes in the worktree"
        elif gitops.ahead(self.cfg, worktree) == 0:
            problem = "the agent made no commits"
        elif gitops.has_merges(self.cfg, worktree):
            problem = "the branch contains a merge commit; history must be linear"
        elif not self.backend.is_remote and queue.is_rejected_sha(self.conn, task_id, gitops.head(worktree)):
            problem = "the branch head is still the exact commit review already rejected"
        else:
            passed, why = gitops.run_guards(self.cfg, worktree, log, {"WORKBOARD_TASK": task_id, "WORKBOARD_BRANCH": branch})
            if not passed:
                problem = why
            else:
                use_refs = use_refs or self.backend.use_handoff_refs()
                if use_refs:
                    try:
                        gitops.push_handoff(self.cfg, worktree, task_id, include_wip=False)
                    except Exception as exc:
                        if isinstance(self.backend, coordinator.RemoteBackend):
                            try:
                                self.backend.client.call("health")
                            except coordinator.CoordinatorTransportError:
                                notes_file = self.cfg.handoff(task_id) / "notes.md"
                                notes_text = notes_file.read_text(encoding="utf-8") if notes_file.is_file() else ""
                                self.backend.spool_rpc(
                                    "task.finish_author",
                                    {"task_id": task_id, "token": token, "ok": True,
                                     "candidate_sha": gitops.head(worktree), "notes_text": notes_text},
                                    worktree=str(worktree), include_wip=False,
                                )
                                return
                        problem = f"could not push handoff ref: {exc}"
        if problem:
            use_refs = use_refs or self.backend.use_handoff_refs()
            wip_sha: str | None = None
            deferred_wt = ""
            if use_refs:
                try:
                    _, wip_sha = gitops.push_handoff(self.cfg, worktree, task_id, include_wip=True)
                except Exception:
                    wip_sha = None
                    if isinstance(self.backend, coordinator.RemoteBackend):
                        deferred_wt = str(worktree)
            t_note = note_takeover(self.cfg, task_id, self.harness.name, "Attempt did not reach review", problem, worktree)
            if isinstance(self.backend, coordinator.RemoteBackend):
                self.backend.finish_author(
                    task_id, token, ok=False, reason=problem.splitlines()[0],
                    quota=quota, aborted=bool(aborted), wip_sha=wip_sha, takeover_note=t_note,
                    deferred_worktree=deferred_wt, include_wip=bool(deferred_wt),
                )
            else:
                self.backend.finish_author(
                    task_id, token, ok=False, reason=problem.splitlines()[0],
                    quota=quota, aborted=bool(aborted), wip_sha=wip_sha, takeover_note=t_note,
                )
            return
        notes_file = self.cfg.handoff(task_id) / "notes.md"
        notes_text = notes_file.read_text(encoding="utf-8") if notes_file.is_file() else ""
        status = self.backend.finish_author(task_id, token, ok=True, candidate_sha=gitops.head(worktree),
                                            notes_text=notes_text)
        if status == "LANDING":
            self._land_step()

    def review(self, claim: dict[str, object]) -> None:
        task_id, token, branch = str(claim["task_id"]), str(claim["token"]), str(claim["branch"])
        use_refs = self.backend.use_handoff_refs()
        worktree = gitops.prepare_worktree(
            self.cfg, task_id, branch, role="review",
            candidate_sha=str(claim.get("candidate_sha") or "") or None,
            use_refs=use_refs,
        )
        if claim.get("notes_text"):
            (self.cfg.handoff(task_id) / "notes.md").write_text(str(claim["notes_text"]), encoding="utf-8")
        verdict_file = prompt.verdict_path(self.cfg, task_id)
        verdict_file.unlink(missing_ok=True)
        log = log_path(self.cfg, task_id, self.harness.name, "review")
        self._run_agent(claim, worktree, log)
        try:
            verdict = json.loads(verdict_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            verdict = None
        if not isinstance(verdict, dict) or not isinstance(verdict.get("passed"), bool):
            self.backend.finish_review(task_id, token, "incomplete", "no readable verdict file")
            return
        if gitops.dirty(worktree) or gitops.head(worktree) != claim["candidate_sha"]:
            self.backend.finish_review(task_id, token, "incomplete", "the reviewer changed the worktree")
            return
        if verdict["passed"]:
            if self.backend.finish_review(task_id, token, "pass", str(verdict.get("summary", ""))) == "LANDING":
                self._land_step()
            return
        defects = [str(d) for d in verdict.get("defects", [])] or ["(the reviewer gave no detail)"]
        t_note = note_takeover(
            self.cfg, task_id, self.harness.name, "Review rejected the branch",
            "Fix each defect, or show with evidence why it is not one:\n" + "\n".join(f"- {d}" for d in defects),
            worktree,
        )
        self.backend.finish_review(task_id, token, "fail", "; ".join(defects), takeover_note=t_note)

    def _prepare_remote_audit(self, job: dict[str, object]) -> tuple[Path, Path]:
        audit_id, job_id, sha = str(job["audit_id"]), str(job["job_id"]), str(job["sha"])
        gitops.fetch(self.cfg)
        worktree = self.cfg.worktree(f"_audit-{audit_id}")
        prepared_marker = self.cfg.state / "audits" / audit_id / ".prepared"
        evidence = self.cfg.state / "audits" / audit_id / job_id
        evidence.mkdir(parents=True, exist_ok=True)
        if not (worktree / ".git").exists():
            worktree.parent.mkdir(parents=True, exist_ok=True)
            gitops.out(self.cfg.repo, "worktree", "add", "--detach", str(worktree), sha)
        else:
            gitops.out(worktree, "checkout", "--force", "--detach", sha)
            gitops.out(worktree, "clean", "-fdq")
        if self.cfg.audit_prepare and not prepared_marker.is_file():
            import subprocess
            log = evidence.parent / "prepare.log"
            with open(log, "ab") as fh:
                done = subprocess.run(self.cfg.audit_prepare, shell=True, cwd=str(worktree), stdout=fh,
                                      stderr=subprocess.STDOUT, env={**os.environ, "WORKBOARD_AUDIT_SHA": sha}, check=False)
            if done.returncode != 0:
                raise RuntimeError(f"[audit] prepare failed with status {done.returncode}; see {log}")
            prepared_marker.write_text(sha + "\n", encoding="utf-8")
        return worktree, evidence

    def audit(self, job: dict[str, object]) -> None:
        """Run one audit job against the shared audit checkout and judge it by its result file."""
        job_id, token = str(job["job_id"]), str(job["token"])
        self._aborted = None
        local_job = dict(job)
        if self.backend.is_remote:
            worktree, evidence = self._prepare_remote_audit(local_job)
            local_job["worktree"] = str(worktree)
            local_job["evidence"] = str(evidence)
        else:
            worktree, evidence = Path(str(local_job["worktree"])), Path(str(local_job["evidence"]))
        result = audits.result_path(evidence)
        result.unlink(missing_ok=True)
        log = log_path(self.cfg, job_id, self.harness.name, "audit")
        prompt_file = evidence / f"prompt-{self.harness.name}.md"
        prompt_file.write_text(
            prompt.render_audit(self.cfg, local_job, self.harness.name, None if self.backend.is_remote else self.conn),
            encoding="utf-8",
        )
        code = runner.run(
            self.harness, worktree, prompt_file, log,
            beat=lambda: self._beat_audit(job_id, token),
            beat_every_s=self.cfg.heartbeat_s, deadline=time.time() + int(local_job["lease_min"]) * 60.0,  # type: ignore[arg-type]
            should_stop=lambda: self.stop, extra_env={**self._agent_env("audit", job_id), "WORKBOARD_ROOT": str(self.cfg.root)})
        quota = code != 0 and runner.quota_hit(self.harness, log)
        aborted = self._aborted or (
            code == runner.STOPPED and directives.abort_directive(
                self.conn, harness=self.harness.name, role="audit", task_id=job_id)
        )
        changed = restore_audit_checkout(worktree, str(local_job["sha"]), evidence)
        patch_text = Path(changed).read_text(encoding="utf-8", errors="replace") if changed and Path(changed).is_file() else ""
        try:
            data = json.loads(result.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        problem = ""
        if aborted:
            problem = f"stopped by operator directive {aborted['directive_id']}: {aborted['message']}"  # type: ignore[index]
        elif code == runner.STOPPED:
            problem = "the lease ended or the worker was stopped before the agent finished"
        elif code != 0:
            problem = f"the agent exited with status {code}" + (" after hitting its usage limit" if quota else "")
        elif changed:
            problem = f"the agent changed the audit checkout; the change was saved to {changed} and undone"
        elif not isinstance(data, dict) or data.get("complete") is not True:
            problem = str((data or {}).get("reason") or (data or {}).get("summary") or "no complete result file")
        self.backend.finish_audit(
            job_id, token, ok=not problem, reason=problem, quota=quota, aborted=bool(aborted),
            result_data=data if isinstance(data, dict) else None, checkout_patch=patch_text,
        )


def restore_audit_checkout(worktree: Path, sha: str, evidence: Path) -> str:
    """Put the shared audit checkout back at its commit, saving any change an agent made as a patch first."""
    status = gitops.dirty(worktree)
    moved = gitops.head(worktree) != sha
    if not status and not moved:
        return ""
    patch = evidence / f"checkout-changes-{datetime.now().strftime('%Y%m%d-%H%M%S')}.patch"
    parts = ["# git status", status, "# uncommitted changes", gitops.git(worktree, "diff", "HEAD").stdout]
    if moved:
        parts += ["# commits made on top of the audited commit", gitops.git(worktree, "log", "-p", f"{sha}..HEAD").stdout]
    for line in status.splitlines():
        if line.startswith("?? "):
            name = worktree / line[3:].strip()
            if name.is_file() and name.stat().st_size < 1_000_000:
                parts += [f"# untracked file {line[3:].strip()}", name.read_text(encoding="utf-8", errors="replace")]
    patch.write_text("\n".join(parts), encoding="utf-8")
    gitops.out(worktree, "reset", "--hard", sha)
    gitops.out(worktree, "clean", "-fd")
    return str(patch)
