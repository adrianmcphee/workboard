"""The task state machine. Every transition happens here, inside one transaction, and leaves an event.

BLOCKED -> READY -> CLAIMED -> AWAITING_REVIEW -> REVIEWING -> LANDING -> DONE
                       |              ^               |           |
                       v              |               v           v
                 NEEDS_TAKEOVER <-----+---------------+-----------+   (then claimed again)
                       |
                       v
                 NEEDS_TRIAGE   (attempt limit reached; a human decides)
"""
from __future__ import annotations

import os
import sqlite3
import time
import uuid

from . import directives, store
from .config import Config

_CLEAR_LEASE = ("lease_owner=NULL, lease_host=NULL, lease_harness=NULL, lease_token=NULL, lease_pid=NULL, "
                "heartbeat_expires_at=NULL, deadline_at=NULL")


def pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


DRAIN_KEY = "fleet_draining"


def draining(conn: sqlite3.Connection) -> bool:
    """True while the whole fleet is draining: no new authoring or audit jobs, reviews and landing continue."""
    return bool(store.get_meta(conn, DRAIN_KEY))


def _set_flag(conn: sqlite3.Connection, key: str, on: bool, actor: str, kinds: tuple[str, str]) -> None:
    with store.write(conn):
        if on:
            store.set_meta(conn, key, str(int(time.time())))
        else:
            conn.execute("DELETE FROM meta WHERE key=?", (key,))
        store.event(conn, actor, kinds[0] if on else kinds[1])


def set_draining(conn: sqlite3.Connection, on: bool, actor: str) -> None:
    _set_flag(conn, DRAIN_KEY, on, actor, ("fleet_drain", "fleet_resume"))


FINISH_ONLY_KEY = "fleet_finish_only"


def finish_only(conn: sqlite3.Connection) -> bool:
    """True while the fleet only finishes started work: reviews, takeovers and landing, never a never-started task."""
    return bool(store.get_meta(conn, FINISH_ONLY_KEY))


def set_finish_only(conn: sqlite3.Connection, on: bool, actor: str) -> None:
    _set_flag(conn, FINISH_ONLY_KEY, on, actor, ("finish_only_on", "finish_only_off"))


LANDING_HOLD_KEY = "landing_hold_all"


def landing_held(conn: sqlite3.Connection) -> bool:
    """True while nothing may land on main: reviewed tasks wait in LANDING, untouched."""
    return bool(store.get_meta(conn, LANDING_HOLD_KEY))


def set_landing_hold(conn: sqlite3.Connection, on: bool, actor: str) -> None:
    _set_flag(conn, LANDING_HOLD_KEY, on, actor, ("landing_hold_on", "landing_hold_off"))


def paths_overlap(left: list[str], right: list[str]) -> bool:
    for a in left:
        for b in right:
            a2, b2 = a.rstrip("/"), b.rstrip("/")
            if a2 == b2 or a2.startswith(b2 + "/") or b2.startswith(a2 + "/"):
                return True
    return False


def _end_attempt(conn: sqlite3.Connection, task_id: str, outcome: str, reason: str, now: float) -> None:
    conn.execute("UPDATE attempts SET ended_at=?, outcome=?, reason=? WHERE task_id=? AND ended_at IS NULL",
                 (now, outcome, reason[:500], task_id))


def _fail_status(cfg: Config, attempts: int) -> str:
    return "NEEDS_TRIAGE" if attempts >= cfg.max_attempts else "NEEDS_TAKEOVER"


def satisfies_requires(requires: list[str], host_tags: set[str]) -> bool:
    return not requires or set(requires) <= host_tags


def _revoked_hosts(conn: sqlite3.Connection) -> set[str]:
    return {str(r[0]) for r in conn.execute("SELECT host_id FROM hosts WHERE revoked=1").fetchall()}


def _other_harnesses_live(conn: sqlite3.Connection, cfg: Config, harness: str, now: float,
                          alive=pid_alive) -> tuple[bool, list[set[str]]]:
    """Whether any worker of a different harness is alive locally or on a fresh remote host, plus their tag sets."""
    live = False
    tag_sets: list[set[str]] = []
    if any(alive(r["pid"]) for r in conn.execute("SELECT pid FROM workers WHERE harness != ?", (harness,)).fetchall()):
        live = True
        tag_sets.append(set(cfg.effective_tags))
    cutoff = now - max(float(cfg.heartbeat_ttl_s), 60.0)
    for row in conn.execute("SELECT tags_json, slots_json FROM hosts WHERE revoked=0 AND last_seen_at>=?",
                            (cutoff,)).fetchall():
        slots = store.loads_dict(row["slots_json"])
        if any(k != harness and int(v or 0) > 0 for k, v in slots.items()):  # type: ignore[arg-type]
            live = True
            tag_sets.append(set(store.loads(row["tags_json"])))
    return live, tag_sets


def _refresh(conn: sqlite3.Connection, cfg: Config, now: float, alive=pid_alive) -> None:
    revoked = _revoked_hosts(conn)
    for row in conn.execute("SELECT * FROM tasks WHERE status IN ('CLAIMED','REVIEWING')").fetchall():
        remote_host = row["lease_host"]
        if remote_host and remote_host in revoked:
            why = "host_revoked"
        elif (row["heartbeat_expires_at"] or 0) < now:
            why = "heartbeat_lost"
        elif (row["deadline_at"] or 0) < now:
            why = "lease_expired"
        elif not remote_host and not alive(row["lease_pid"]):
            why = "worker_gone"
        else:
            continue
        if row["status"] == "CLAIMED":
            status = _fail_status(cfg, row["attempts"])
            conn.execute(f"UPDATE tasks SET status=?, avoid_harness=?, reason=?, updated_at=?, {_CLEAR_LEASE} WHERE task_id=?",
                         (status, row["lease_harness"], why, now, row["task_id"]))
        else:
            status = "AWAITING_REVIEW"
            conn.execute(f"UPDATE tasks SET status=?, avoid_harness=?, reason=?, updated_at=?, {_CLEAR_LEASE} WHERE task_id=?",
                         (status, row["lease_harness"], f"review_{why}", now, row["task_id"]))
        _end_attempt(conn, row["task_id"], "expired", why, now)
        store.event(conn, "system", "lease_expired", row["task_id"], f"{why} -> {status}", now)
    for row in conn.execute("SELECT * FROM tasks WHERE status='LANDING' AND lease_host IS NOT NULL").fetchall():
        if (row["lease_host"] in revoked or (row["heartbeat_expires_at"] or 0) < now
                or (row["deadline_at"] or 0) < now):
            conn.execute(f"UPDATE tasks SET {_CLEAR_LEASE}, updated_at=? WHERE task_id=?", (now, row["task_id"]))
            store.event(conn, "system", "landing_lease_expired", row["task_id"], str(row["lease_host"]), now)
    done = {r[0] for r in conn.execute("SELECT task_id FROM tasks WHERE status='DONE'")}
    for row in conn.execute("SELECT task_id, depends_json FROM tasks WHERE status='BLOCKED'").fetchall():
        if all(dep in done for dep in store.loads(row["depends_json"])):
            conn.execute("UPDATE tasks SET status='READY', updated_at=? WHERE task_id=?", (now, row["task_id"]))
            store.event(conn, "system", "ready", row["task_id"], "", now)


def refresh(conn: sqlite3.Connection, cfg: Config, now: float | None = None, alive=pid_alive) -> None:
    """Expire dead leases and release tasks whose dependencies are all done."""
    with store.write(conn):
        _refresh(conn, cfg, now or time.time(), alive)


def _lease(conn: sqlite3.Connection, cfg: Config, row: sqlite3.Row, status: str, role: str, harness: str,
           worker: str, pid: int, minutes: int, now: float, host_id: str = "") -> dict[str, object]:
    token = str(uuid.uuid4())
    attempts = row["attempts"] + (1 if role == "author" else 0)
    conn.execute(
        "UPDATE tasks SET status=?, attempts=?, lease_owner=?, lease_host=?, lease_harness=?, lease_token=?, lease_pid=?, "
        "claimed_at=?, heartbeat_expires_at=?, deadline_at=?, updated_at=? WHERE task_id=?",
        (status, attempts, worker, host_id or None, harness, token, pid, now, now + cfg.heartbeat_ttl_s,
         now + minutes * 60.0, now, row["task_id"]))
    conn.execute("INSERT INTO attempts (task_id, role, harness, worker, host, started_at) VALUES (?,?,?,?,?,?)",
                 (row["task_id"], role, harness, worker, host_id, now))
    detail = f"attempt {attempts}" + (f" on {host_id}" if host_id else "")
    store.event(conn, worker, f"claimed_{role}", row["task_id"], detail, now)
    return {"claimed": True, "role": role, "task_id": row["task_id"], "title": row["title"],
            "branch": row["branch"], "token": token, "lease_min": minutes, "brief_path": row["brief_path"],
            "takeover": row["status"] == "NEEDS_TAKEOVER", "candidate_sha": row["candidate_sha"],
            "wip_sha": row["wip_sha"], "notes_text": row["notes_text"], "takeover_text": row["takeover_text"],
            "requires": store.loads(row["requires_json"]), "team_item": row["team_item"],
            "paths": store.loads(row["paths_json"]), "attempt": attempts}


def claim(conn: sqlite3.Connection, cfg: Config, harness: str, worker: str, pid: int, *,
          usage_verdict: dict[str, object] | None = None, task_id: str | None = None,
          now: float | None = None, load: float | None = None, alive=pid_alive,
          review_only: bool = False, host_id: str = "", host_tags: list[str] | None = None) -> dict[str, object]:
    """Hand one unit of work to a worker: a review first, then a takeover, then fresh work.

    With `review_only`, stop after the review step, so the worker can offer audit work next.
    While the fleet is draining, reviews are still handed out so in-flight work lands, but no authoring is,
    unless a person names the task. In finish-only mode, reviews and takeovers are handed out but a READY task
    that was never started is not, unless a person names it.
    """
    now = now or time.time()
    tags_set = set(host_tags if host_tags is not None else cfg.effective_tags)
    with store.write(conn):
        _refresh(conn, cfg, now, alive)
        if host_id:
            hrow = conn.execute("SELECT draining, revoked FROM hosts WHERE host_id=?", (host_id,)).fetchone()
            if hrow and hrow["revoked"]:
                return {"claimed": False, "reason": "host_revoked"}
            host_draining = bool(hrow and hrow["draining"])
        else:
            host_draining = False
        if not conn.execute(f"SELECT 1 FROM tasks WHERE status IN ({','.join('?' * len(store.OPEN_STATUSES))}) LIMIT 1",
                            store.OPEN_STATUSES).fetchone():
            return {"claimed": False, "reason": "board_complete"}
        cool = conn.execute("SELECT cooldown_until FROM harness_state WHERE harness=?", (harness,)).fetchone()
        if cool and cool[0] > now:
            return {"claimed": False, "reason": "harness_cooldown", "retry_after_s": int(cool[0] - now)}

        if cfg.review_required and not task_id:
            waiting = conn.execute("SELECT * FROM tasks WHERE status='AWAITING_REVIEW' "
                                   "ORDER BY priority DESC, updated_at ASC").fetchall()
            others_live, other_tag_sets = _other_harnesses_live(conn, cfg, harness, now, alive)
            pick = None
            for prefer_platform_match in (True, False):
                for row in waiting:
                    req = store.loads(row["requires_json"])
                    me_matches = satisfies_requires(req, tags_set)
                    if prefer_platform_match and not me_matches:
                        continue
                    if not prefer_platform_match and not me_matches:
                        # Defer if a cross-harness worker on a host matching `requires` is live and wait hasn't elapsed
                        waited_platform = now - (row["updated_at"] or now) >= cfg.review_fallback_s
                        if not waited_platform and any(satisfies_requires(req, ts) for ts in other_tag_sets):
                            continue
                    if directives.claim_blocker(conn, harness=harness, role="review", task_id=row["task_id"], now=now):
                        continue
                    if row["avoid_harness"] == harness and len(waiting) > 1:
                        continue
                    independent = row["author_harness"] != harness
                    waited = now - (row["updated_at"] or now) >= cfg.review_fallback_s
                    if independent or not cfg.cross_harness or not others_live or waited:
                        pick = row
                        break
                if pick is not None:
                    break
            if pick is not None:
                return _lease(conn, cfg, pick, "REVIEWING", "review", harness, worker, pid,
                              cfg.review_lease_min, now, host_id=host_id)
        if review_only:
            blocker = directives.claim_blocker(conn, harness=harness, role="review", now=now) if not task_id else None
            if blocker:
                return {"claimed": False, "reason": "directive", "directive_id": blocker["directive_id"],
                        "mode": blocker["mode"], "message": blocker["message"]}
            return {"claimed": False, "reason": "no_review_work"}
        if host_draining and not task_id:
            return {"claimed": False, "reason": "host_draining"}
        if draining(conn) and not task_id:
            return {"claimed": False, "reason": "draining"}
        if not task_id:
            blocker = directives.claim_blocker(conn, harness=harness, role="author", now=now)
            if blocker:
                return {"claimed": False, "reason": "directive", "directive_id": blocker["directive_id"],
                        "mode": blocker["mode"], "message": blocker["message"]}

        coding = conn.execute("SELECT COUNT(*) FROM tasks WHERE status='CLAIMED'").fetchone()[0]
        if coding >= cfg.max_coding:
            return {"claimed": False, "reason": "capacity", "coding": coding, "max_coding": cfg.max_coding}
        if cfg.max_load > 0 and (load if load is not None else os.getloadavg()[0]) > cfg.max_load:
            return {"claimed": False, "reason": "machine_load"}
        if usage_verdict and not usage_verdict.get("allow", True) and not task_id:
            return {"claimed": False, **{k: v for k, v in usage_verdict.items() if k != "allow"}}

        if task_id:
            row = conn.execute("SELECT * FROM tasks WHERE task_id=? AND status IN ('READY','NEEDS_TAKEOVER','NEEDS_TRIAGE')",
                               (task_id,)).fetchone()
            if row is None:
                return {"claimed": False, "reason": "task_not_claimable"}
            if not satisfies_requires(store.loads(row["requires_json"]), tags_set):
                return {"claimed": False, "reason": "host_requirements", "requires": store.loads(row["requires_json"])}
        else:
            raw_candidates = conn.execute("SELECT * FROM tasks WHERE status IN ('READY','NEEDS_TAKEOVER')").fetchall()
            refused_fresh = False
            if finish_only(conn):
                refused_fresh = any(c["status"] == "READY" for c in raw_candidates)
                raw_candidates = [c for c in raw_candidates if c["status"] == "NEEDS_TAKEOVER"]
            refused_requires = False
            matching_candidates = []
            for cand in raw_candidates:
                if satisfies_requires(store.loads(cand["requires_json"]), tags_set):
                    matching_candidates.append(cand)
                else:
                    refused_requires = True
            task_blocker = None
            candidates = []
            for cand in matching_candidates:
                b = directives.claim_blocker(conn, harness=harness, role="author", task_id=cand["task_id"], now=now)
                if b:
                    task_blocker = task_blocker or b
                else:
                    candidates.append(cand)
            if not candidates:
                if task_blocker:
                    return {"claimed": False, "reason": "directive", "directive_id": task_blocker["directive_id"],
                            "mode": task_blocker["mode"], "message": task_blocker["message"]}
                if refused_requires:
                    return {"claimed": False, "reason": "host_requirements"}
                return {"claimed": False, "reason": "finish_only" if refused_fresh else "no_ready_work"}
            flight = {r["task_id"]: store.loads(r["paths_json"]) for r in conn.execute(
                f"SELECT task_id, paths_json FROM tasks WHERE status IN ({','.join('?' * len(store.IN_FLIGHT))})",
                store.IN_FLIGHT).fetchall()}

            def rank(r: sqlite3.Row) -> tuple:
                mine = store.loads(r["paths_json"])
                clash = any(paths_overlap(mine, other) for tid, other in flight.items() if tid != r["task_id"])
                takeover = r["status"] == "NEEDS_TAKEOVER"
                bonus = 10 if r["harness_pref"] == harness else 0
                # A takeover already owns its paths, so only fresh work is steered away from a clash.
                return (r["avoid_harness"] == harness, not takeover, clash and not takeover,
                        -(r["priority"] + bonus), r["updated_at"])

            row = sorted(candidates, key=rank)[0]
        return _lease(conn, cfg, row, "CLAIMED", "author", harness, worker, pid, row["lease_min"], now, host_id=host_id)


def heartbeat(conn: sqlite3.Connection, cfg: Config, task_id: str, token: str, now: float | None = None) -> bool:
    now = now or time.time()
    with store.write(conn):
        row = conn.execute("SELECT status, lease_harness FROM tasks WHERE task_id=? AND lease_token=? AND deadline_at>?",
                           (task_id, token, now)).fetchone()
        if row is None:
            return False
        role = "author" if row["status"] == "CLAIMED" else "review"
        if directives.abort_directive(conn, harness=row["lease_harness"], role=role, task_id=task_id, now=now):
            return False
        conn.execute("UPDATE tasks SET heartbeat_expires_at=? WHERE task_id=? AND lease_token=?",
                     (now + cfg.heartbeat_ttl_s, task_id, token))
        return True


def is_rejected_sha(conn: sqlite3.Connection, task_id: str, sha: str) -> bool:
    return conn.execute("SELECT 1 FROM review_rejections WHERE task_id=? AND candidate_sha=?",
                        (task_id, sha)).fetchone() is not None


def _held(conn: sqlite3.Connection, task_id: str, token: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM tasks WHERE task_id=? AND lease_token=?", (task_id, token)).fetchone()


def cool_down(conn: sqlite3.Connection, cfg: Config, harness: str, task_id: str | None, now: float) -> None:
    """Rest a harness that hit its usage limit. Runs inside the caller's transaction."""
    harness_cfg = cfg.harnesses.get(harness)
    until = now + (harness_cfg.cooldown_min if harness_cfg else 30) * 60.0
    conn.execute("INSERT INTO harness_state (harness, cooldown_until, last_error) VALUES (?,?,'quota') "
                 "ON CONFLICT(harness) DO UPDATE SET cooldown_until=excluded.cooldown_until, last_error='quota'",
                 (harness, until))
    store.event(conn, "system", "harness_cooldown", task_id, f"{harness} until {int(until)}", now)


def _append_takeover(existing: str | None, addition: str) -> str:
    add = addition.strip()
    if not add:
        return existing or ""
    base = (existing or "").rstrip()
    return (f"{base}\n\n{add}\n" if base else f"{add}\n")


def finish_author(conn: sqlite3.Connection, cfg: Config, task_id: str, token: str, *, ok: bool,
                  candidate_sha: str | None = None, reason: str = "", quota: bool = False,
                  aborted: bool = False, wip_sha: str | None = None, notes_text: str | None = None,
                  takeover_note: str = "", now: float | None = None) -> str | None:
    """Record the end of an authoring attempt. Returns the new status, or None if the lease was lost."""
    now = now or time.time()
    with store.write(conn):
        row = _held(conn, task_id, token)
        if row is None:
            return None
        harness = row["lease_harness"]
        if quota:
            cool_down(conn, cfg, harness, task_id, now)
        if ok:
            status = "AWAITING_REVIEW" if cfg.review_required else "LANDING"
            notes_val = notes_text if notes_text is not None else row["notes_text"]
            conn.execute(f"UPDATE tasks SET status=?, candidate_sha=?, wip_sha=NULL, notes_text=?, author_harness=?, "
                         f"avoid_harness=NULL, reason=NULL, updated_at=?, {_CLEAR_LEASE} WHERE task_id=?",
                         (status, candidate_sha, notes_val, harness, now, task_id))
            _end_attempt(conn, task_id, "ready", "", now)
        else:
            # A quota stop or operator directive abort is not the slice's fault, so it does not spend an attempt.
            attempts = max(0, row["attempts"] - (1 if (quota or aborted) else 0))
            avoid = None if aborted else harness
            status = _fail_status(cfg, attempts)
            merged_takeover = _append_takeover(row["takeover_text"], takeover_note)
            conn.execute(f"UPDATE tasks SET status=?, attempts=?, wip_sha=?, takeover_text=?, avoid_harness=?, reason=?, "
                         f"updated_at=?, {_CLEAR_LEASE} WHERE task_id=?",
                         (status, attempts, wip_sha, merged_takeover, avoid, reason[:500], now, task_id))
            outcome = "aborted" if aborted else ("quota" if quota else "incomplete")
            _end_attempt(conn, task_id, outcome, reason, now)
        store.event(conn, row["lease_owner"], "author_finished", task_id, f"{status} {reason}".strip(), now)
        return status


def finish_review(conn: sqlite3.Connection, cfg: Config, task_id: str, token: str, verdict: str,
                  notes: str = "", takeover_note: str = "", now: float | None = None) -> str | None:
    """verdict is `pass`, `fail`, or `incomplete` (the reviewer produced no verdict)."""
    now = now or time.time()
    with store.write(conn):
        row = _held(conn, task_id, token)
        if row is None:
            return None
        merged_takeover = row["takeover_text"]
        if verdict == "pass":
            status, avoid, reason = "LANDING", None, None
        elif verdict == "fail":
            status, avoid, reason = _fail_status(cfg, row["attempts"]), None, "review_rejected"
            merged_takeover = _append_takeover(row["takeover_text"], takeover_note)
            if row["candidate_sha"]:
                conn.execute("INSERT OR IGNORE INTO review_rejections (task_id, candidate_sha, at) VALUES (?,?,?)",
                             (task_id, row["candidate_sha"], now))
        else:
            last_author = conn.execute("SELECT COALESCE(MAX(id), 0) FROM attempts WHERE task_id=? AND role='author'",
                                       (task_id,)).fetchone()[0]
            stalls = conn.execute("SELECT COUNT(*) FROM attempts WHERE task_id=? AND role='review' AND outcome='incomplete' "
                                  "AND id>?", (task_id, last_author)).fetchone()[0]
            if stalls >= 2:  # a third reviewer in a row produced no verdict: stop looping and hand it back
                status, avoid, reason = _fail_status(cfg, row["attempts"]), None, "review_never_completed"
            else:
                status, avoid, reason = "AWAITING_REVIEW", row["lease_harness"], "review_incomplete"
        conn.execute(f"UPDATE tasks SET status=?, takeover_text=?, avoid_harness=?, reason=?, updated_at=?, {_CLEAR_LEASE} "
                     "WHERE task_id=?", (status, merged_takeover, avoid, reason, now, task_id))
        _end_attempt(conn, task_id, verdict, notes, now)
        store.event(conn, row["lease_owner"], f"review_{verdict}", task_id, notes[:300], now)
        return status


def landed(conn: sqlite3.Connection, cfg: Config, task_id: str, sha: str, actor: str = "system",
           now: float | None = None) -> None:
    now = now or time.time()
    with store.write(conn):
        conn.execute(f"UPDATE tasks SET status='DONE', landed_sha=?, landed_at=?, reason=NULL, updated_at=?, {_CLEAR_LEASE} "
                     "WHERE task_id=?", (sha, now, now, task_id))
        store.event(conn, actor, "landed", task_id, sha, now)
        _refresh(conn, cfg, now)


def take_landing(conn: sqlite3.Connection, task_id: str, worker: str, pid: int, alive=pid_alive) -> bool:
    """Reserve a LANDING task so only one process rebases its worktree at a time."""
    with store.write(conn):
        row = conn.execute("SELECT lease_pid, lease_host, heartbeat_expires_at FROM tasks WHERE task_id=? AND status='LANDING'",
                           (task_id,)).fetchone()
        if row is None:
            return False
        if row["lease_host"] and (row["heartbeat_expires_at"] or 0) >= time.time():
            return False
        if not row["lease_host"] and row["lease_pid"] and row["lease_pid"] != pid and alive(row["lease_pid"]):
            return False
        conn.execute("UPDATE tasks SET lease_owner=?, lease_host=NULL, lease_pid=? WHERE task_id=?", (worker, pid, task_id))
        return True


def claim_landing(conn: sqlite3.Connection, cfg: Config, host_id: str, host_tags: list[str],
                  worker: str, pid: int, now: float | None = None) -> dict[str, object]:
    """Delegate a LANDING task whose `requires` tags the coordinator cannot satisfy locally to an authorized host."""
    now = now or time.time()
    if landing_held(conn):
        return {"claimed": False, "reason": "landing_hold_all"}
    master_tags = set(cfg.effective_tags)
    worker_tags = set(host_tags)
    with store.write(conn):
        _refresh(conn, cfg, now)
        hrow = conn.execute("SELECT can_land, revoked FROM hosts WHERE host_id=?", (host_id,)).fetchone()
        if not hrow or hrow["revoked"] or not hrow["can_land"]:
            return {"claimed": False, "reason": "landing_not_authorized"}
        rows = conn.execute("SELECT * FROM tasks WHERE status='LANDING' ORDER BY priority DESC, updated_at ASC").fetchall()
        for row in rows:
            if row["lease_token"] or (row["lease_pid"] and not row["lease_host"] and pid_alive(row["lease_pid"])):
                continue
            req = store.loads(row["requires_json"])
            if not req or satisfies_requires(req, master_tags):
                continue  # the coordinator itself lands tasks it satisfies
            if not satisfies_requires(req, worker_tags):
                continue
            token = str(uuid.uuid4())
            conn.execute(
                "UPDATE tasks SET lease_owner=?, lease_host=?, lease_token=?, lease_pid=?, claimed_at=?, "
                "heartbeat_expires_at=?, deadline_at=?, updated_at=? WHERE task_id=?",
                (worker, host_id, token, pid, now, now + cfg.heartbeat_ttl_s,
                 now + cfg.review_lease_min * 60.0, now, row["task_id"]),
            )
            store.event(conn, worker, "claimed_landing", row["task_id"], f"on {host_id}", now)
            return {
                "claimed": True, "task_id": row["task_id"], "title": row["title"], "branch": row["branch"],
                "candidate_sha": row["candidate_sha"], "token": token, "lease_min": cfg.review_lease_min,
                "requires": req,
            }
    return {"claimed": False, "reason": "no_landing_work"}


def finish_landing(conn: sqlite3.Connection, cfg: Config, task_id: str, token: str, *, ok: bool,
                   landed_sha: str = "", reason: str = "", takeover_note: str = "", actor: str = "system",
                   now: float | None = None) -> str | None:
    now = now or time.time()
    with store.write(conn):
        row = conn.execute("SELECT * FROM tasks WHERE task_id=? AND status='LANDING' AND lease_token=?",
                           (task_id, token)).fetchone()
        if row is None:
            return None
        if ok:
            conn.execute(f"UPDATE tasks SET status='DONE', landed_sha=?, landed_at=?, reason=NULL, updated_at=?, "
                         f"{_CLEAR_LEASE} WHERE task_id=?", (landed_sha, now, now, task_id))
            store.event(conn, actor, "landed", task_id, landed_sha, now)
            _refresh(conn, cfg, now)
            return "DONE"
        status = _fail_status(cfg, row["attempts"])
        merged_takeover = _append_takeover(row["takeover_text"], takeover_note)
        conn.execute(f"UPDATE tasks SET status=?, takeover_text=?, avoid_harness=NULL, reason=?, updated_at=?, "
                     f"{_CLEAR_LEASE} WHERE task_id=?", (status, merged_takeover, reason[:500], now, task_id))
        store.event(conn, actor, "land_failed", task_id, reason[:500], now)
        return status


def land_failed(conn: sqlite3.Connection, cfg: Config, task_id: str, reason: str, takeover_note: str = "",
                now: float | None = None) -> str:
    now = now or time.time()
    with store.write(conn):
        row = conn.execute("SELECT attempts, takeover_text FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        status = _fail_status(cfg, row["attempts"] if row else 0)
        merged = _append_takeover(row["takeover_text"] if row else "", takeover_note)
        conn.execute(f"UPDATE tasks SET status=?, takeover_text=?, avoid_harness=NULL, reason=?, updated_at=?, {_CLEAR_LEASE} "
                     "WHERE task_id=? AND status='LANDING'", (status, merged, reason[:500], now, task_id))
        store.event(conn, "system", "land_failed", task_id, reason[:500], now)
        return status


def requeue(conn: sqlite3.Connection, task_id: str, actor: str = "human", now: float | None = None) -> str:
    """Give a parked or cancelled task a fresh set of attempts."""
    now = now or time.time()
    with store.write(conn):
        row = conn.execute("SELECT status, attempts, candidate_sha FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        if row is None:
            raise KeyError(task_id)
        if row["status"] in ("DONE", "CLAIMED", "REVIEWING", "LANDING"):
            raise ValueError(f"{task_id} is {row['status']} and cannot be requeued")
        status = "NEEDS_TAKEOVER" if row["attempts"] else "BLOCKED"
        conn.execute("UPDATE tasks SET status=?, attempts=0, avoid_harness=NULL, reason='requeued', updated_at=? WHERE task_id=?",
                     (status, now, task_id))
        store.event(conn, actor, "requeued", task_id, status, now)
        return status


def cancel(conn: sqlite3.Connection, task_id: str, actor: str = "human", now: float | None = None) -> None:
    """Stop a task. A worker holding it loses its lease at the next heartbeat and stops its agent."""
    now = now or time.time()
    with store.write(conn):
        cur = conn.execute(f"UPDATE tasks SET status='CANCELLED', reason='cancelled', updated_at=?, {_CLEAR_LEASE} "
                           "WHERE task_id=? AND status!='DONE'", (now, task_id))
        if cur.rowcount != 1:
            raise ValueError(f"{task_id} is done or unknown")
        _end_attempt(conn, task_id, "cancelled", "", now)
        store.event(conn, actor, "cancelled", task_id, "", now)


def set_priority(conn: sqlite3.Connection, task_id: str, priority: int, actor: str = "human",
                 now: float | None = None) -> None:
    with store.write(conn):
        cur = conn.execute("UPDATE tasks SET priority=?, updated_at=? WHERE task_id=?", (priority, now or time.time(), task_id))
        if cur.rowcount != 1:
            raise KeyError(task_id)
        store.event(conn, actor, "priority", task_id, str(priority), now)
