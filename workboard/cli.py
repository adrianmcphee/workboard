"""The `workboard` command."""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime
import json
import os
import shlex
from pathlib import Path
import sys

from . import __version__, activity, audits, builds, compile_queue, config, control, coordinator, dashboard, directives, interventions, mbr, movecheck, queue, store, tasks, team, team_mcp, template, train, usage, worker


def _open(args: argparse.Namespace):
    cfg = config.load(Path(args.root) if getattr(args, "root", None) else None)
    return cfg, store.connect(cfg)


def _remote_client(cfg: config.Config, args: argparse.Namespace) -> coordinator.RemoteClient | None:
    explicit = getattr(args, "remote", None)
    url = (str(explicit).strip() if explicit else "") or cfg.coordinator_url
    return coordinator.RemoteClient(cfg, url=url) if url else None


def cmd_init(args: argparse.Namespace) -> int:
    root = Path(args.root or ".").resolve()
    target = root / config.CONFIG_NAME
    if target.exists():
        print(f"{target} already exists")
        return 1
    target.write_text(template.WORKBOARD_TOML.format(name=root.name), encoding="utf-8")
    example = root / "workboard" / "tasks" / "example-task.md"
    example.parent.mkdir(parents=True, exist_ok=True)
    if not example.exists():
        example.write_text(template.EXAMPLE_TASK, encoding="utf-8")
    print(f"wrote {target}\nwrote {example}\nAdd `.workboard/` and `.worktrees/` to .gitignore, enable a [harness.*] block, then run `workboard sync`.")
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    cfg, conn = _open(args)
    result = tasks.sync(conn, cfg)
    queue.refresh(conn, cfg)
    print(f"{result['files']} task file(s), {result['added']} new")
    for error in result["errors"]:  # type: ignore[union-attr]
        print(f"error: {error}")
    return 1 if result["errors"] else 0


def cmd_status(args: argparse.Namespace) -> int:
    cfg, conn = _open(args)
    conn.close()
    remote = _remote_client(cfg, args)
    snap = remote.call("status.snapshot") if remote else dashboard.snapshot(cfg)
    if args.json:
        print(json.dumps(snap, indent=2, default=str))
        return 0
    counts = snap["counts"]
    print(f"{snap['project']}  {snap['generated_at']}  load {snap['load']}/{snap['cores']}  {snap['free_gib']} GiB free")
    print("  " + "  ".join(f"{k}={v}" for k, v in sorted(counts.items())) if counts else "  no tasks")  # type: ignore[union-attr]
    for h in snap.get("hosts") or []:  # type: ignore[union-attr]
        tags = ",".join(h.get("tags") or []) or "-"
        slots = ",".join(f"{k}={v}" for k, v in sorted((h.get("live_slots") or {}).items())) or "idle"
        print(f"  host: {h['host_id']} [{h['state']}] tags={tags} workers={slots} load={h['load']}/{h.get('cores') or '?'} free={h['free_gib']}GiB")
    queue_view = snap.get("compile") or {}
    if queue_view.get("enabled"):  # type: ignore[union-attr]
        mem = queue_view.get("memory") or {}  # type: ignore[union-attr]
        print(f"  compile: {len(queue_view['holders'])}/{queue_view['slots']} slot(s) held, "  # type: ignore[index]
              f"{len(queue_view['waiters'])} waiting, longest wait {round(queue_view['longest_wait_s'] / 60)}m"  # type: ignore[index]
              + (f", {mem['mem_available_pct']:.0f}% memory free" if mem.get("mem_available_pct") is not None else ""))
    if snap.get("draining"):
        print("  fleet: draining (no new authoring or audit jobs); `workboard resume` undoes it")
    if snap.get("finish_only"):
        print("  fleet: finish-only (reviews, takeovers and landing; no never-started work); `workboard finish-only off` undoes it")
    if snap.get("landing_held"):
        print("  landing: held (nothing lands on main); `workboard landing-hold off` releases it")
    for item in snap.get("directives") or []:  # type: ignore[union-attr]
        print(f"  directive: {item['directive_id']} [{item['mode']}] ({item['scope']}): {item['message']}")
    for line in snap["usage_lines"]:  # type: ignore[union-attr]
        print(f"  usage: {line}")
    for build in snap["train"]["builds"][:2]:  # type: ignore[index]
        print(f"  build: {build['label']} in {build['minutes_away']}m, cutoff {build['cutoff']}, {len(build['tasks'])} slice(s) in flight")
    latest = snap["builds"]["latest"]  # type: ignore[index]
    if latest:
        print(f"  sign-off: build {latest['id']}, {len(latest['pending'])} of {len(latest['slices'])} awaiting a verdict")
    view = snap.get("audits") or {}
    if view.get("latest"):  # type: ignore[union-attr]
        live = view["live_findings"]  # type: ignore[index]
        print(f"  audit: {view['latest']['audit_id']} {view['latest']['status'].lower()}, "  # type: ignore[index]
              f"live findings P0={live.get('P0', 0)} P1={live.get('P1', 0)} P2={live.get('P2', 0)}")
    cards = snap["interventions"]
    print(f"\npotential interventions ({len(cards)})")  # type: ignore[arg-type]
    for card in cards:  # type: ignore[union-attr]
        print(f"  [{card['severity']}] {card['title']}\n      {card['what']}\n      -> {card['action']}")
    return 0


def cmd_board(args: argparse.Namespace) -> int:
    cfg, conn = _open(args)
    conn.close()
    remote = _remote_client(cfg, args)
    snap = remote.call("status.snapshot") if remote else dashboard.snapshot(cfg)
    for task in snap["tasks"]:  # type: ignore[union-attr]
        who = (task["lease_harness"] or task["author_harness"] or "") + (f"@{task['lease_host']}" if task.get("lease_host") else "")
        req = f" [{','.join(task['requires'])}]" if task.get("requires") else ""
        print(f"{task['status']:16s} {task['task_id']:32s} p{task['priority']:<5d} a{task['attempts']} {who:16s} {(task['reason'] or '') + req}".rstrip())
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    cfg, conn = _open(args)
    remote = _remote_client(cfg, args)
    if remote:
        conn.close()
        res = remote.call("task.show", {"task": args.task})
        row, evs = res["task"], res["events"]  # type: ignore[assignment]
    else:
        row = conn.execute("SELECT * FROM tasks WHERE task_id=?", (args.task,)).fetchone()
        if row is None:
            conn.close()
            print(f"unknown task {args.task}")
            return 1
        evs = list(conn.execute("SELECT at, actor, kind, detail FROM events WHERE task_id=? ORDER BY id", (args.task,)))
        conn.close()
    for key in ("task_id", "title", "status", "branch", "priority", "attempts", "author_harness", "lease_host",
                "requires_json", "team_item", "reason", "candidate_sha", "wip_sha", "landed_sha", "brief_path"):
        if key in row.keys():  # type: ignore[union-attr]
            print(f"{key:15s} {row[key]}")  # type: ignore[index]
    print(f"{'worktree':15s} {cfg.worktree(args.task)}\n{'handoff':15s} {cfg.handoff(args.task)}")
    for ev in evs:  # type: ignore[union-attr]
        print(f"  {datetime.fromtimestamp(float(ev['at'])).strftime('%m-%d %H:%M')} {ev['kind']:18s} {ev['actor']} {ev['detail']}")  # type: ignore[index]
    return 0


def cmd_add(args: argparse.Namespace) -> int:
    cfg, conn = _open(args)
    brief = Path(args.brief).read_text(encoding="utf-8") if args.brief else sys.stdin.read()
    requires = [part.strip() for item in (args.requires or []) for part in item.split(",") if part.strip()]
    remote = _remote_client(cfg, args)
    if remote:
        conn.close()
        remote.call("task.add", {
            "id": args.id, "title": args.title, "brief": brief, "priority": args.priority,
            "paths": args.path, "depends_on": args.depends_on, "requires": requires, "team_item": args.team_item,
        })
        print(f"added {args.id}")
        return 0
    tasks.add(conn, cfg, args.id, args.title, brief, priority=args.priority, paths=args.path,
              depends_on=args.depends_on, requires=requires, team_item=args.team_item)
    queue.refresh(conn, cfg)
    conn.close()
    print(f"added {args.id}")
    return 0


def cmd_requeue(args: argparse.Namespace) -> int:
    cfg, conn = _open(args)
    remote = _remote_client(cfg, args)
    if remote:
        conn.close()
        res = remote.call("task.requeue", {"task": args.task})
        print(f"{args.task} -> {res['status']}")
        return 0
    print(f"{args.task} -> {queue.requeue(conn, args.task)}")
    conn.close()
    return 0


def cmd_cancel(args: argparse.Namespace) -> int:
    cfg, conn = _open(args)
    remote = _remote_client(cfg, args)
    if remote:
        conn.close()
        remote.call("task.cancel", {"task": args.task})
        print(f"{args.task} cancelled")
        return 0
    queue.cancel(conn, args.task)
    coordinator.team_announce(cfg, conn, args.task, "done", "cancelled")
    conn.close()
    print(f"{args.task} cancelled")
    return 0


def cmd_priority(args: argparse.Namespace) -> int:
    cfg, conn = _open(args)
    remote = _remote_client(cfg, args)
    if remote:
        conn.close()
        remote.call("task.priority", {"task": args.task, "priority": args.priority})
        print(f"{args.task} priority {args.priority}")
        return 0
    queue.set_priority(conn, args.task, args.priority)
    conn.close()
    print(f"{args.task} priority {args.priority}")
    return 0


def cmd_up(args: argparse.Namespace) -> int:
    cfg, conn = _open(args)
    if args.host:
        if not args.harness or args.slots is None:
            raise ValueError("pass --harness and --slots when setting target slots on a remote --host")
        targets = coordinator.set_host_target_slots(conn, args.host, args.harness, args.slots, actor="cli")
        conn.close()
        print(f"{args.host}:{args.harness}: target {targets[args.harness]} slot(s)")
        return 0
    for name in ([args.harness] if args.harness else list(cfg.harnesses)):
        slots = args.slots if args.slots is not None else cfg.harnesses[name].slots
        result = control.set_slots(cfg, conn, name, slots)
        print(f"{name}: {slots} slot(s), started {result['started']}, draining {result['draining']}")
    conn.close()
    return 0


def cmd_down(args: argparse.Namespace) -> int:
    cfg, conn = _open(args)
    if args.host:
        if not args.harness:
            raise ValueError("pass --harness when draining workers on a remote --host (or use `workboard host drain <host>`)")
        coordinator.set_host_target_slots(conn, args.host, args.harness, 0, actor="cli")
        conn.close()
        print(f"{args.host}:{args.harness}: target 0 slot(s); workers stop after their current task")
        return 0
    if args.now:
        pids = control.stop_now(cfg, conn, args.harness)
        control.wait_stopped(conn, pids)
        conn.close()
        print(f"stopped {len(pids)} worker(s); their tasks are queued as takeovers")
        return 0
    for name in ([args.harness] if args.harness else list(cfg.harnesses)):
        control.set_slots(cfg, conn, name, 0)
        print(f"{name}: draining; workers stop after their current task")
    conn.close()
    return 0


def in_flight(conn) -> dict[str, int]:
    marks = ",".join("?" * len(store.IN_FLIGHT))
    return {r[0]: r[1] for r in conn.execute(f"SELECT status, COUNT(*) FROM tasks WHERE status IN ({marks}) GROUP BY status",
                                             store.IN_FLIGHT)}


def cmd_drain(args: argparse.Namespace) -> int:
    cfg, conn = _open(args)
    remote = _remote_client(cfg, args)
    if remote:
        conn.close()
        remote.call("fleet.drain")
        print("draining: workers take no new authoring or audit jobs; reviews and landing continue.")
        return 0
    queue.set_draining(conn, True, "cli")
    flying = in_flight(conn)
    conn.close()
    print("draining: workers take no new authoring or audit jobs; reviews and landing continue.")
    print("in flight: " + ("  ".join(f"{k}={v}" for k, v in sorted(flying.items())) or "nothing"))
    print("Watch `workboard status`; undo with `workboard resume`.")
    return 0


def cmd_resume(args: argparse.Namespace) -> int:
    cfg, conn = _open(args)
    remote = _remote_client(cfg, args)
    if remote:
        conn.close()
        remote.call("fleet.resume")
        print("resumed: workers claim new work again")
        return 0
    queue.set_draining(conn, False, "cli")
    conn.close()
    print("resumed: workers claim new work again")
    return 0


def cmd_finish_only(args: argparse.Namespace) -> int:
    cfg, conn = _open(args)
    remote = _remote_client(cfg, args)
    if remote:
        conn.close()
        remote.call("fleet.finish_only", {"on": args.state == "on"})
    else:
        queue.set_finish_only(conn, args.state == "on", "cli")
        conn.close()
    if args.state == "on":
        print("finish-only: workers take reviews, takeovers and landing, and start no task or audit job that never began.")
        print("Undo with `workboard finish-only off`.")
    else:
        print("finish-only off: workers start new work again")
    return 0


def cmd_landing_hold(args: argparse.Namespace) -> int:
    cfg, conn = _open(args)
    remote = _remote_client(cfg, args)
    if remote:
        conn.close()
        remote.call("fleet.landing_hold", {"on": args.state == "on"})
        waiting = 0
    else:
        queue.set_landing_hold(conn, args.state == "on", "cli")
        waiting = in_flight(conn).get("LANDING", 0)
        conn.close()
    if args.state == "on":
        print(f"landing held: nothing lands on main and the landing step touches neither the queue nor git; {waiting} task(s) wait in LANDING.")
        print("Undo with `workboard landing-hold off`.")
    else:
        print("landing released: reviewed tasks land again")
    return 0


def cmd_move_check(args: argparse.Namespace) -> int:
    cfg, conn = _open(args)
    report = movecheck.check(cfg, conn)
    print(json.dumps(report, indent=2) if args.json else "\n".join(movecheck.lines(report)))
    return 1 if report["would_lose"] or report["jobs_running"] else 0


def cmd_move_archive(args: argparse.Namespace) -> int:
    cfg, conn = _open(args)
    result = movecheck.archive(cfg, conn, apply=args.apply, date=args.date, max_file_mb=args.max_file_mb)
    print(json.dumps(result, indent=2) if args.json else "\n".join(movecheck.archive_lines(result)))
    return 0 if result["ok"] else 1


def cmd_directive(args: argparse.Namespace) -> int:
    cfg, conn = _open(args)
    remote = _remote_client(cfg, args)
    if args.directive_cmd == "set":
        if remote:
            conn.close()
            res = remote.call("directive.set", {
                "mode": args.mode, "message": args.message, "harness": args.harness,
                "role": args.role, "task": args.task, "ttl_min": args.ttl_min, "kill_builds": args.kill_builds,
            })
        else:
            res = directives.set_directive(
                conn, mode=args.mode, message=args.message, harness=args.harness, role=args.role,
                task_id=args.task, ttl_min=args.ttl_min, kill_builds=args.kill_builds,
                valid_harnesses=set(cfg.harnesses) or None, actor="cli",
            )
            conn.close()
        if args.json:
            print(json.dumps(res, indent=2))
            return 0
        row = res["directive"]  # type: ignore[index]
        stopped = len(res["signalled_builds"])  # type: ignore[arg-type]
        extra = f"; stopped {stopped} running compile(s)" if stopped else ""
        print(f"{row['directive_id']} [{row['mode']}] ({row['scope']}): {row['message']}{extra}")
        return 0
    if args.directive_cmd == "clear":
        if remote:
            conn.close()
            ids = remote.call("directive.clear", {"directive_id": args.directive_id, "all": args.all})["cleared"]  # type: ignore[assignment]
        else:
            ids = directives.clear(conn, directive_id=args.directive_id, clear_all=args.all, actor="cli")
            conn.close()
        print(f"cleared {', '.join(ids)}" if ids else "nothing active matched")  # type: ignore[arg-type]
        return 0
    if remote:
        conn.close()
        payload = remote.call("directive.list", {"all": args.all})
        rows, live = payload["directives"], payload["active_builds"]  # type: ignore[assignment]
    else:
        rows = directives.list_all(conn, include_inactive=args.all)
        live = directives.live_builds(conn)
        conn.close()
    if args.json:
        print(json.dumps({"directives": rows, "active_builds": live}, indent=2))
        return 0
    if not rows:
        print("no active directives")
    for row in rows:  # type: ignore[union-attr]
        state = "" if row.get("effective_active", True) else " (inactive)"
        ttl = f", {row['remaining_s']}s left" if row.get("remaining_s") is not None else ""
        print(f"{row['directive_id']}{state} [{row['mode']}] ({row['scope']}{ttl}): {row['message']}")
    for b in live:  # type: ignore[union-attr]
        print(f"  compile pid={b['pid']} slot={b['slot']} task={b['task_id'] or '-'} {b['age_s']}s: {b['cmd']}")
    return 0


def cmd_worker(args: argparse.Namespace) -> int:
    cfg, conn = _open(args)
    conn.close()
    return worker.Worker(cfg, args.harness, args.slot, args.once).run()


def cmd_land(args: argparse.Namespace) -> int:
    cfg, conn = _open(args)
    result = worker.land_pending(cfg, conn, "cli")
    if result.get("reason") == "landing_hold_all":
        print("landing is held (landing_hold_all); nothing landed. `workboard landing-hold off` releases it.")
        return 0
    print(f"landed {result['landed']} task(s)")
    return 0


def cmd_build(args: argparse.Namespace) -> int:
    cfg, conn = _open(args)
    record = builds.run(cfg, conn)
    if record.get("unchanged"):
        print(f"main is unchanged since build {record['id']}")
        return 0
    print(f"build {record['id']} {record['result']}: {len(record['slices'])} slice(s), {len(record['missed'])} missed, log {record['log']}")
    return 0 if record["result"] == "built" else 1


def cmd_builds(args: argparse.Namespace) -> int:
    cfg, _ = _open(args)
    if args.build or args.latest:
        record = builds.find(cfg, args.build or None)
        print(f"build {record['id']} ({record['slot']}) {record['result']} at {str(record['sha'])[:9]}, {record['commit_count']} commit(s)")
        for piece in record["slices"]:  # type: ignore[union-attr]
            verdict = record["signoff"].get(piece["task_id"], {}).get("verdict", "awaiting sign-off")  # type: ignore[union-attr]
            print(f"  {piece['task_id']:32s} {piece['author']} / {piece['reviewer']}  {verdict}\n      {piece['title']}")
        for missed in record["missed"]:  # type: ignore[union-attr]
            print(f"  {missed:32s} missed this build")
        return 0
    for record in builds.records(cfg):
        print(f"{record['id']}  {record['result']:6s} {record['slot']:17s} {len(record['slices'])} slice(s), "
              f"{len(builds.pending(record))} awaiting sign-off, {len(record['missed'])} missed")
    return 0


def cmd_signoff(args: argparse.Namespace) -> int:
    cfg, conn = _open(args)
    entry = builds.sign(cfg, conn, args.build or None, args.task, args.verdict == "accept", args.note)
    print(f"{args.task} {entry['verdict']}" + (f"; queued {entry['followup']}" if entry.get("followup") else ""))
    return 0


def cmd_usage(args: argparse.Namespace) -> int:
    cfg, _ = _open(args)
    snap = usage.collect(cfg)
    print(json.dumps(snap, indent=2) if args.json else "\n".join(usage.lines(snap)) or "no harness configured")
    return 0


def cmd_interventions(args: argparse.Namespace) -> int:
    cfg, conn = _open(args)
    compiling = compile_queue.view(cfg.state, cfg.compile_slots) if cfg.compile_slots > 0 else None
    cards = interventions.collect(cfg, conn, usage.snapshot(cfg), worker.live_slots(conn), train.manifest(conn, cfg, datetime.now()),
                                  compiling)
    if args.json:
        print(json.dumps(cards, indent=2))
        return 0
    for card in cards:
        print(f"[{card['severity']}] {card['title']}\n    {card['what']}\n    -> {card['action']}")
    return 0


def cmd_events(args: argparse.Namespace) -> int:
    cfg, conn = _open(args)
    remote = _remote_client(cfg, args)
    if remote:
        conn.close()
        rows = remote.call("events.list", {"limit": args.limit})["events"]  # type: ignore[assignment]
    else:
        rows = list(reversed(conn.execute("SELECT at, actor, kind, task_id, detail FROM events ORDER BY id DESC LIMIT ?",
                                          (args.limit,)).fetchall()))
        conn.close()
    for ev in rows:  # type: ignore[union-attr]
        print(f"{datetime.fromtimestamp(float(ev['at'])).strftime('%m-%d %H:%M:%S')} {ev['kind']:18s} {ev['task_id'] or '-':28s} {ev['actor']} {ev['detail']}")  # type: ignore[index]
    return 0


def cmd_audit(args: argparse.Namespace) -> int:
    cfg, conn = _open(args)
    remote = _remote_client(cfg, args)
    act = args.audit_cmd
    if remote and act in ("findings", "file", "verify", "triage"):
        conn.close()
        if act == "findings":
            rows = remote.call("audit.findings", {"untriaged": args.untriaged, "state": args.state})["findings"]  # type: ignore[assignment]
            if args.json:
                print(json.dumps(rows, indent=2))
                return 0
            for row in rows:  # type: ignore[union-attr]
                print(f"{row['finding_id']} {row['severity']} {row['state']:17s} {row['task_id']:24s} {row['root_cause'] or '':8s} {row['title']}")
            return 0
        if act == "file":
            ev_files = coordinator.prepare_evidence_upload(args.evidence)
            result = remote.call("audit.file", {
                "task": args.task, "severity": args.severity, "title": args.title, "repro": args.repro,
                "expected": args.expected, "job": args.job, "audit": args.audit, "refs": args.ref,
                "step": args.step, "reference": args.reference, "evidence_files": ev_files,
            })
            print(f"{result['finding_id']} {'filed' if result['created'] else 'already filed; sighting added'}")
            return 0
        if act == "verify":
            ev_files = coordinator.prepare_evidence_upload(args.evidence)
            result = remote.call("audit.verify", {
                "finding": args.finding, "result": args.result, "job": args.job, "audit": args.audit,
                "note": args.note, "evidence_files": ev_files,
            })
            print(f"{result['finding_id']} {result['state']}")
            return 0
        if args.group:
            result = remote.call("audit.triage", {
                "group": args.group, "title": args.title, "severity": args.severity, "task": args.task,
                "root_cause": args.root_cause, "job": args.job, "audit": args.audit,
            })
            print(f"{result['root_cause']} -> {result['fix_task']}" + (" (queued)" if result["queued"] else " (already in flight)"))
            return 0
        target, state = (args.duplicate, "duplicate") if args.duplicate else (args.propose_wont_fix, "wont-fix-proposed")
        if not target:
            raise audits.AuditError("triage needs --group, --duplicate or --propose-wont-fix")
        result = remote.call("audit.triage", {"finding": target, "state": state, "note": args.note, "job": args.job, "audit": args.audit})
        print(f"{result['finding_id']} {result['state']}")
        return 0
    if act == "open":
        result = audits.open_audit(cfg, conn, sha=args.sha, build_id=args.build, quick=args.quick)
        if not result["opened"]:
            print(f"{result['audit_id']}: {result['reason']}")
            return 0
        jobs = ", ".join(f"{n} {k}" for k, n in sorted(result["jobs"].items()))  # type: ignore[union-attr]
        print(f"opened audit {result['audit_id']} of {str(result['sha'])[:9]}: {jobs}\ncheckout {result['worktree']}")
        return 0
    if act == "status":
        view = audits.overview(conn)
        latest = view["latest"]
        if not latest:
            print("no audit has been opened; run `workboard audit open` after a build")
            return 0
        print(f"audit {latest['audit_id']} ({latest['status'].lower()}) of {latest['sha'][:9]}")  # type: ignore[index]
        print("  jobs: " + ("  ".join(f"{k}={v}" for k, v in sorted(view["jobs"].items())) or "none"))  # type: ignore[union-attr]
        print("  live findings: " + ("  ".join(f"{k}={v}" for k, v in sorted(view["live_findings"].items())) or "none"))  # type: ignore[union-attr]
        for finding in view["awaiting_decision"]:  # type: ignore[union-attr]
            print(f"  {finding}: wont-fix proposed; decide with `workboard audit decide {finding} --wont-fix|--reopen`")
        for job in view["parked_jobs"]:  # type: ignore[union-attr]
            print(f"  {job}: parked after repeated attempts; `workboard audit requeue {job}`")
        return 0
    if act == "jobs":
        audit = audits.resolve_audit(conn, args.audit)
        for row in conn.execute("SELECT job_id, kind, status, attempts, lease_harness, finished_by, reason FROM audit_jobs "
                                "WHERE audit_id=? ORDER BY job_id", (audit["audit_id"],)):
            who = row["lease_harness"] or row["finished_by"] or ""
            print(f"{row['status']:13s} {row['job_id']:48s} a{row['attempts']} {who:10s} {row['reason'] or ''}")
        return 0
    if act == "findings":
        rows = audits.untriaged(conn) if args.untriaged else conn.execute(
            "SELECT * FROM findings" + (" WHERE state=?" if args.state else "") + " ORDER BY seq",
            (args.state,) if args.state else ()).fetchall()
        if args.json:
            print(json.dumps([dict(r) for r in rows], indent=2))
            return 0
        for row in rows:
            print(f"{row['finding_id']} {row['severity']} {row['state']:17s} {row['task_id']:24s} {row['root_cause'] or '':8s} {row['title']}")
        return 0
    if act == "show":
        row = conn.execute("SELECT * FROM findings WHERE finding_id=?", (args.finding,)).fetchone()
        if row is None:
            print(f"unknown finding {args.finding}")
            return 1
        for key in ("finding_id", "severity", "state", "task_id", "title", "repro", "expected", "reference", "step",
                    "refs_json", "root_cause", "fix_task", "fixed_sha", "regression_json", "verified_audit"):
            print(f"{key:15s} {row[key]}")
        for note in conn.execute("SELECT at, actor, kind, note, commit_sha FROM finding_notes WHERE finding_id=? ORDER BY id", (args.finding,)):
            when = datetime.fromtimestamp(note["at"]).strftime("%m-%d %H:%M")
            print(f"  {when} {note['kind']:20s} {note['actor']} {note['note']} {note['commit_sha'] or ''}".rstrip())
        return 0
    if act == "file":
        result = audits.file_finding(cfg, conn, task_id=args.task, severity=args.severity, title=args.title, repro=args.repro,
                                     expected=args.expected, job_id=args.job, audit_id=args.audit, refs=args.ref,
                                     step=args.step, reference=args.reference, evidence=args.evidence)
        print(f"{result['finding_id']} {'filed' if result['created'] else 'already filed; sighting added'}")
        return 0
    if act == "verify":
        result = audits.verify(conn, args.finding, args.result, job_id=args.job, audit_id=args.audit, note=args.note,
                               evidence=args.evidence)
        print(f"{result['finding_id']} {result['state']}")
        return 0
    if act == "triage":
        if args.group:
            result = audits.triage_group(cfg, conn, [f.strip() for f in args.group.split(",") if f.strip()], title=args.title,
                                         severity=args.severity, task_id=args.task, root_cause=args.root_cause,
                                         job_id=args.job, audit_id=args.audit)
            print(f"{result['root_cause']} -> {result['fix_task']}" + (" (queued)" if result["queued"] else " (already in flight)"))
            return 0
        target, state = (args.duplicate, "duplicate") if args.duplicate else (args.propose_wont_fix, "wont-fix-proposed")
        if not target:
            raise audits.AuditError("triage needs --group, --duplicate or --propose-wont-fix")
        result = audits.mark(conn, target, state, args.note, job_id=args.job, audit_id=args.audit)
        print(f"{result['finding_id']} {result['state']}")
        return 0
    if act == "decide":
        result = audits.mark(conn, args.finding, "wont-fix" if args.wont_fix else "open", args.note, audit_id=args.audit)
        print(f"{result['finding_id']} {result['state']}")
        return 0
    if act == "requeue":
        audits.requeue_job(conn, args.job)
        print(f"{args.job} requeued")
        return 0
    if act == "reconcile":
        result = audits.reconcile(cfg, conn)
        print(f"fixed: {', '.join(result['fixed']) or 'none'}; trailers without a regression test: {', '.join(result['refused']) or 'none'}")
        return 0
    summary = audits.report(cfg, conn, args.audit)
    print(json.dumps(summary, indent=2) if args.json else
          f"audit {summary['audit_id']} {str(summary['status']).lower()}: {summary['findings_new']} new finding(s), "
          f"{summary['verified_here']} fix(es) verified, {summary['reopened_here']} reopened, "
          f"{len(summary['escapes'])} escape(s); report in {audits.audit_dir(cfg, str(summary['audit_id'])) / 'report.md'}")  # type: ignore[arg-type]
    return 0


def cmd_dashboard(args: argparse.Namespace) -> int:
    cfg, conn = _open(args)
    conn.close()
    remote = _remote_client(cfg, args)
    server = dashboard.serve(cfg, args.host, args.port, remote_client=remote)
    host, port = server.server_address[:2]
    suffix = f" (remote {remote.url})" if remote else ""
    print(f"Workboard dashboard for {cfg.name}{suffix}: http://{host}:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    cfg, conn = _open(args)
    conn.close()
    server = coordinator.serve_http(cfg, args.bind, tls_terminated=True if args.tls_terminated else None)
    host, port = server.server_address[:2]
    print(f"Workboard coordinator for {cfg.name}: http://{host}:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


def cmd_flush(args: argparse.Namespace) -> int:
    cfg, conn = _open(args)
    try:
        if not cfg.is_remote_worker:
            print("nothing to flush (this checkout is not configured with a remote [coordinator] url)")
            return 0
        res = coordinator.RemoteBackend(cfg, conn).flush_pending()
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            print(f"flushed {res['sent']} pending report(s); {res['remaining']} still waiting for connectivity")
        return 0 if res["remaining"] == 0 else 1
    finally:
        conn.close()
def cmd_coordinator_rpc(args: argparse.Namespace) -> int:
    cfg = config.load(Path(args.root) if getattr(args, "root", None) else None)
    return coordinator.serve_stdio_rpc(cfg)


def cmd_host(args: argparse.Namespace) -> int:
    cfg, conn = _open(args)
    try:
        act = args.host_cmd
        if act == "add":
            tags = [p.strip() for item in (args.tags or []) for p in item.split(",") if p.strip()] if args.tags is not None else None
            info = coordinator.add_host(conn, args.host_id, tags=tags, can_land=args.can_land, actor="cli")
            if args.json:
                print(json.dumps(info, indent=2))
            else:
                print(f"registered host {info['host_id']} (tags: {', '.join(info['tags']) or 'auto'}, can_land: {info['can_land']})")  # type: ignore[arg-type]
                print(f"token (shown once; save with mode 0600 in token_file on {info['host_id']}):\n{info['token']}")
            return 0
        if act == "list":
            rows = coordinator.list_hosts(conn, cfg)
            if args.json:
                print(json.dumps(rows, indent=2))
                return 0
            if not rows:
                print("no worker hosts registered")
                return 0
            for h in rows:
                tags = ",".join(h["tags"]) or "-"  # type: ignore[arg-type]
                slots = ",".join(f"{k}={v}" for k, v in sorted(h["live_slots"].items())) or "idle"  # type: ignore[union-attr]
                age = f"{h['age_s']}s ago" if h["age_s"] is not None else "never"
                land = " can-land" if h["can_land"] else ""
                print(f"{h['host_id']:20s} {h['state']:10s} tags={tags:22s} workers={slots:16s} seen={age}{land}")
            return 0
        if act == "tags":
            clean = coordinator.set_host_tags(conn, args.host_id, [args.tags], pinned=not args.unpin, actor="cli")
            print(f"{args.host_id} tags: {', '.join(clean) or '(none)'}")
            return 0
        if act in ("drain", "resume"):
            coordinator.set_host_draining(conn, args.host_id, act == "drain", actor="cli")
            print(f"{args.host_id}: {'draining' if act == 'drain' else 'resumed'}")
            return 0
        if act in ("allow-land", "deny-land"):
            coordinator.set_host_can_land(conn, args.host_id, act == "allow-land", actor="cli")
            print(f"{args.host_id}: can_land={act == 'allow-land'}")
            return 0
        if act == "rotate-token":
            tok = coordinator.rotate_token(conn, args.host_id, actor="cli")
            print(f"rotated token for {args.host_id} (shown once):\n{tok}")
            return 0
        coordinator.revoke_host(conn, cfg, args.host_id, actor="cli")
        print(f"revoked {args.host_id}; any leases it held were returned to the queue")
        return 0
    finally:
        conn.close()


def cmd_pull_team(args: argparse.Namespace) -> int:
    from dataclasses import replace
    cfg, conn = _open(args)
    try:
        if args.socket:
            cfg = replace(cfg, team_board_socket=args.socket)
        req = [p.strip() for item in (args.requires or []) for p in item.split(",") if p.strip()]
        res = coordinator.pull_team_items(cfg, conn, item_id=args.item, requires=req or None, actor="cli")
        if args.json:
            print(json.dumps(res, indent=2))
            return 0
        if res["queued"]:
            print("queued from team board: " + ", ".join(res["queued"]))  # type: ignore[arg-type]
        else:
            print("no new actionable items on team board")
        return 0
    finally:
        conn.close()


def _activity_config(args: argparse.Namespace) -> config.Config:
    root = args.root or os.environ.get("WORKBOARD_ROOT")
    return config.load(Path(root) if root else None)


def _activity_database(args: argparse.Namespace) -> Path:
    if state := os.environ.get("WORKBOARD_ACTIVITY_STATE"):
        return Path(state).expanduser().resolve() / "workboard.db"
    return _activity_config(args).db


def cmd_run(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve() if args.root else Path.cwd()
    cfg_opt: config.Config | None = None
    if not os.environ.get("WORKBOARD_ACTIVITY_STATE"):
        cfg_opt = _activity_config(args)
        root = cfg_opt.root
    cwd = Path(args.cwd).resolve() if args.cwd else root if args.root else Path.cwd()
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if cfg_opt is not None and cfg_opt.is_remote_worker:
        return activity.run_remote(coordinator.RemoteClient(cfg_opt), command, cwd=cwd, root=root,
                                   session=args.session, harness=args.harness, task=args.task, private=args.private)
    with closing(store.connect_database(_activity_database(args))) as conn:
        return activity.run(conn, command, cwd=cwd, root=root, session=args.session, harness=args.harness,
                            task=args.task, private=args.private)


def cmd_jobs(args: argparse.Namespace) -> int:
    if not os.environ.get("WORKBOARD_ACTIVITY_STATE"):
        cfg_opt = _activity_config(args)
        if cfg_opt.is_remote_worker:
            rows = coordinator.RemoteClient(cfg_opt).call(
                "activity.jobs", {"session": args.session, "active": args.active}
            )["jobs"]  # type: ignore[assignment]
            if args.json:
                print(json.dumps(rows, indent=2))
            else:
                for row in rows:  # type: ignore[union-attr]
                    command = shlex.join(row["argv"]) if row["argv"] else "[private command]"
                    status = f"exit {row['exit_code']}" if row["state"] == "exited" else row["state"]
                    print(f"{row['id']}  {row['host']}/{row['session']}  {status}  {command}")
            return 0
    with closing(store.connect_database(_activity_database(args))) as conn:
        rows = activity.jobs(conn, session=args.session, active=args.active)
    if args.json:
        print(json.dumps(rows, indent=2))
    else:
        for row in rows:
            command = shlex.join(row["argv"]) if row["argv"] else "[private command]"
            status = f"exit {row['exit_code']}" if row["state"] == "exited" else row["state"]
            print(f"{row['id']}  {row['host']}/{row['session']}  {status}  {command}")
    return 0


def cmd_message(args: argparse.Namespace) -> int:
    if not os.environ.get("WORKBOARD_ACTIVITY_STATE"):
        cfg_opt = _activity_config(args)
        if cfg_opt.is_remote_worker:
            client = coordinator.RemoteClient(cfg_opt)
            if args.message_cmd == "send":
                print(client.call("activity.message_send", {"session": args.session, "body": args.body})["id"])
            elif args.message_cmd == "ack":
                client.call("activity.message_ack", {"session": args.session, "id": args.id})
            else:
                rows = client.call("activity.message_inbox", {"session": args.session, "all": args.all})["messages"]  # type: ignore[assignment]
                if args.json:
                    print(json.dumps(rows, indent=2))
                else:
                    for row in rows:  # type: ignore[union-attr]
                        state = "acknowledged" if row["acknowledged_at"] is not None else "pending"
                        print(f"{row['id']}  {state}  {row['body']}")
            return 0
    with closing(store.connect_database(_activity_database(args))) as conn:
        if args.message_cmd == "send":
            print(activity.send(conn, args.session, args.body))
        elif args.message_cmd == "ack":
            activity.acknowledge(conn, args.session, args.id)
        else:
            rows = activity.inbox(conn, args.session, include_acknowledged=args.all)
            if args.json:
                print(json.dumps(rows, indent=2))
            else:
                for row in rows:
                    state = "acknowledged" if row["acknowledged_at"] is not None else "pending"
                    print(f"{row['id']}  {state}  {row['body']}")
    return 0


def team_fields(pairs: list[str]) -> dict[str, object]:
    """Turn name=value words into the fields of a request."""
    fields: dict[str, object] = {}
    for pair in pairs:
        key, equals, value = pair.partition("=")
        if not equals:
            raise ValueError(f"write {pair!r} as name=value")
        whole = key in ("item", "update", "feedback", "post", "rule", "question", "choice", "read_up_to", "after", "before")
        if whole and value.isdigit():
            fields[key] = int(value)
        elif key == "hours":
            try:
                fields[key] = float(value)
            except ValueError:
                fields[key] = value
        elif key == "urgent":
            fields[key] = value == "yes"
        else:
            fields[key] = value
    return fields


def _format_pulse(view: dict[str, object]) -> str:
    state = "PAUSED" if view.get("paused") else "Working"
    lines = [f"Team board: {state}"]
    for warn in view.get("quiet_connectors") or []:  # type: ignore[union-attr]
        lines.append(f"  WARNING: {warn}")
    work = view.get("active_work") or []
    lines.append(f"\nActive & upcoming work ({len(work)}):")  # type: ignore[arg-type]
    for w in work:  # type: ignore[union-attr]
        extra = ", ".join(p for p in (
            w.get("host") or "",
            f"branch {w['branch']}" if w.get("branch") else "",
            f"paths {w['paths']}" if w.get("paths") else "",
            f"item #{w['item']}" if w.get("item") else "",
            f"eta {w['eta']}" if w.get("eta") else "",
        ) if p)
        lines.append(f"  [{w['status']}] {w['key']} ({w['who']}{', ' + extra if extra else ''}): {w['summary']}")
    items = view.get("items") or []
    lines.append(f"\nOpen items ({len(items)}):")  # type: ignore[arg-type]
    for item in items:  # type: ignore[union-attr]
        who = item.get("owner") or (f"offered to {item['offered_to']}" if item.get("offered_to") else "unassigned")
        step = f" [{item['step']}]" if item.get("step") else ""
        nxt = f" — next: {item['next']}" if item.get("next") else ""
        lines.append(f"  #{item['id']} ({item['kind']}, {who}){step}: {item['title']}{nxt}")
    questions = view.get("open_questions") or []
    if questions:
        lines.append(f"\nOpen questions waiting on you ({len(questions)}):")  # type: ignore[arg-type]
        for q in questions:  # type: ignore[union-attr]
            opts = " | ".join(f"{idx}. {opt}" for idx, opt in enumerate(q["options"], 1))
            lines.append(f"  Q{q['id']} (item #{q['item']}, {q['member']}): {q['text']}  [{opts}]")
    pending_fb = [f for f in (view.get("recent_feedback") or []) if not f.get("response")]  # type: ignore[union-attr]
    if pending_fb:
        lines.append(f"\nUnanswered messages to the team ({len(pending_fb)}):")
        for f in pending_fb:
            to = f" -> {f['asked']}" if f.get("asked") else ""
            lines.append(f"  F{f['id']}{to}: {f['text']}")
    gaps = [d for d in (view.get("duties") or []) if d.get("status") != "looked after"]  # type: ignore[union-attr]
    lines.append(f"\nDuties: {len(view.get('duties') or [])} total, {len(gaps)} needing attention")  # type: ignore[arg-type]
    for d in gaps[:8]:
        lines.append(f"  D{d['id']} {d['title']} ({d['owner']}/{d['standin']}): {d['status']}")
    return "\n".join(lines)


TEAM_ALIASES = {"say": "heard", "answer": "answered"}


def cmd_team(args: argparse.Namespace) -> int:
    if args.verb == "serve":
        team.serve(Path(args.args[0] if args.args else "team.toml"))
        return 0
    if args.verb == "verify-log":
        settings = team.load_settings(Path(args.args[0] if args.args else "team.toml"))
        print(f"{team.Team(Path(settings['db']), settings).verify_log()} entries hold")
        return 0
    if args.verb == "connect":
        if len(args.args) != 2 or args.args[0] != "mbr":
            raise ValueError("write it as: workboard team connect mbr <settings.toml> [--once] [--dry-run]")
        return mbr.connect(Path(args.args[1]), once=args.once, dry_run=args.dry_run)
    if args.verb == "raw":
        line = sys.stdin.buffer.readline(team.MAX_REQUEST + 2)
        if not line:
            raise ValueError("expected one JSON request line on stdin")
        try:
            answer = team.raw_exchange(line, args.socket)
        except team.Refused as exc:
            answer = json.dumps({"refused": str(exc)}).encode("utf-8") + b"\n"
        sys.stdout.buffer.write(answer if answer.endswith(b"\n") else answer + b"\n")
        sys.stdout.buffer.flush()
        return 0
    if args.verb == "mcp":
        return team_mcp.serve_stdio(args.socket)
    verb = TEAM_ALIASES.get(args.verb, args.verb.replace("-", "_"))
    reply = team.request(verb, team_fields(args.args), args.socket)
    if verb == "pulse" and not args.json:
        print(_format_pulse(reply))
        return 0
    print(json.dumps(reply, indent=2, ensure_ascii=False))
    return 0


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(prog="workboard", description="A work queue and control room for parallel coding agents.")
    top.add_argument("--version", action="version", version=__version__)
    top.add_argument("--root", help="project directory holding workboard.toml (default: search upward from here)")
    top.add_argument("--remote", help="coordinator URL (ssh://host/path or http(s)://host:port) overriding workboard.toml")
    sub = top.add_subparsers(dest="cmd", required=True)

    def add(name: str, fn, help_text: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_text)
        p.set_defaults(fn=fn)
        return p

    add("init", cmd_init, "write a starter workboard.toml and an example task")
    add("sync", cmd_sync, "load task files into the queue")
    add("status", cmd_status, "summary and potential interventions").add_argument("--json", action="store_true")
    add("board", cmd_board, "every task, one per line")
    add("show", cmd_show, "one task with its history").add_argument("task")
    p = add("add", cmd_add, "queue a task that has no file; the brief comes from --brief or stdin")
    p.add_argument("id")
    p.add_argument("--title", required=True)
    p.add_argument("--brief")
    p.add_argument("--priority", type=int, default=100)
    p.add_argument("--path", action="append", default=[])
    p.add_argument("--depends-on", action="append", default=[])
    p.add_argument("--requires", action="append", default=[], help="required host capability tags (e.g. macos,xcode)")
    p.add_argument("--team-item", type=int, help="linked operational team board item id")
    add("requeue", cmd_requeue, "give a parked or cancelled task fresh attempts").add_argument("task")
    add("cancel", cmd_cancel, "stop a task").add_argument("task")
    p = add("priority", cmd_priority, "change a task's priority")
    p.add_argument("task")
    p.add_argument("priority", type=int)
    p = add("up", cmd_up, "start workers, or change how many run")
    p.add_argument("--harness")
    p.add_argument("--slots", type=int)
    p.add_argument("--host", help="adjust target slots on a registered remote worker host")
    p = add("down", cmd_down, "stop workers after their current task (--now stops them immediately)")
    p.add_argument("--harness")
    p.add_argument("--now", action="store_true")
    p.add_argument("--host", help="drain a harness on a registered remote worker host")
    add("drain", cmd_drain, "stop new authoring and audit jobs on every harness; in-flight work still lands")
    add("resume", cmd_resume, "undo `workboard drain`")
    add("finish-only", cmd_finish_only, "finish started work (reviews, takeovers, landing) and start nothing new"
        ).add_argument("state", choices=("on", "off"))
    add("landing-hold", cmd_landing_hold, "hold every landing so main stays where it is (for example during a release)"
        ).add_argument("state", choices=("on", "off"))
    add("move-check", cmd_move_check, "check for unarchived work or running jobs before moving"
        ).add_argument("--json", action="store_true")
    p = add("move-archive", cmd_move_archive, "snapshot dirty worktrees and push unique refs/stashes to refs/archive/<date>/")
    p.add_argument("--apply", action="store_true", help="snapshot, push and confirm on the remote (default: dry run)")
    p.add_argument("--date", help="archive folder date (default: today YYYY-MM-DD)")
    p.add_argument("--max-file-mb", type=int, default=50)
    p.add_argument("--json", action="store_true")
    p = add("run", cmd_run, "run a foreground command and record its outcome")
    for flag in ("session", "harness", "task"):
        p.add_argument(f"--{flag}", default="")
    p.add_argument("--cwd", help="directory in which to run the command")
    p.add_argument("--private", action="store_true", help="record the job without storing any arguments")
    p.add_argument("command", nargs=argparse.REMAINDER)
    p = add("jobs", cmd_jobs, "show the latest recorded jobs")
    p.add_argument("--session")
    p.add_argument("--active", action="store_true", help="show jobs with no recorded exit")
    p.add_argument("--json", action="store_true")
    p = add("message", cmd_message, "send, read or acknowledge a session message")
    messages = p.add_subparsers(dest="message_cmd", required=True)
    p = messages.add_parser("send")
    p.add_argument("session")
    p.add_argument("body")
    p = messages.add_parser("inbox")
    p.add_argument("session")
    p.add_argument("--all", action="store_true", help="include acknowledged messages")
    p.add_argument("--json", action="store_true")
    p = messages.add_parser("ack")
    p.add_argument("session")
    p.add_argument("id")
    p = add("directive", cmd_directive, "broadcast scoped instructions, pause claims, wrap up or cancel builds")
    dsub = p.add_subparsers(dest="directive_cmd", required=True)
    ds = dsub.add_parser("set", help="add an active directive")
    ds.add_argument("--mode", choices=directives.MODES, required=True)
    ds.add_argument("--message", required=True)
    ds.add_argument("--harness")
    ds.add_argument("--role", choices=directives.ROLES)
    ds.add_argument("--task", help="exact task/job id or glob such as export-*")
    ds.add_argument("--ttl-min", type=float)
    ds.add_argument("--kill-builds", action="store_true")
    ds.add_argument("--json", action="store_true")
    dl = dsub.add_parser("list", help="list active directives and tracked compiles")
    dl.add_argument("--all", action="store_true")
    dl.add_argument("--json", action="store_true")
    dc = dsub.add_parser("clear", help="clear one directive or --all")
    dc.add_argument("directive_id", nargs="?")
    dc.add_argument("--all", action="store_true")
    p = add("worker", cmd_worker, "run one worker in the foreground")
    p.add_argument("--harness", required=True)
    p.add_argument("--slot", type=int, default=1)
    p.add_argument("--once", action="store_true", help="take one piece of work, then exit")
    add("land", cmd_land, "land every reviewed task that is waiting")
    add("build", cmd_build, "build the head of main and record its manifest")
    p = add("builds", cmd_builds, "list builds, or show one")
    p.add_argument("build", nargs="?")
    p.add_argument("--latest", action="store_true")
    p = add("signoff", cmd_signoff, "accept or reject a slice in a build")
    p.add_argument("verdict", choices=("accept", "reject"))
    p.add_argument("task")
    p.add_argument("--note", default="")
    p.add_argument("--build")
    add("usage", cmd_usage, "subscription allowance, resets and pace").add_argument("--json", action="store_true")
    add("interventions", cmd_interventions, "decisions waiting on a human").add_argument("--json", action="store_true")
    add("events", cmd_events, "the event log").add_argument("--limit", type=int, default=40)
    p = add("audit", cmd_audit, "audit what landed and track every defect to a verified fix")
    asub = p.add_subparsers(dest="audit_cmd", required=True)
    a = asub.add_parser("open", help="open an audit of the latest good build (or --build, or --sha)")
    a.add_argument("--build")
    a.add_argument("--sha")
    a.add_argument("--quick", action="store_true", help="only verify fixes and run checklists marked quick")
    asub.add_parser("status", help="the latest audit, live findings and decisions waiting on a person")
    asub.add_parser("jobs", help="the jobs of an audit").add_argument("--audit")
    a = asub.add_parser("findings", help="list findings")
    a.add_argument("--untriaged", action="store_true")
    a.add_argument("--state")
    a.add_argument("--json", action="store_true")
    asub.add_parser("show", help="one finding with its history").add_argument("finding")
    a = asub.add_parser("file", help="record a defect (agents pass --job; a person may pass --audit or nothing)")
    for flag in ("--job", "--audit", "--step", "--reference"):
        a.add_argument(flag)
    a.add_argument("--task", required=True, help="the task that owns the defect")
    a.add_argument("--severity", required=True, choices=audits.SEVERITIES)
    a.add_argument("--title", required=True)
    a.add_argument("--repro", required=True)
    a.add_argument("--expected", required=True)
    a.add_argument("--ref", action="append", default=[])
    a.add_argument("--evidence", action="append", default=[])
    a = asub.add_parser("verify", help="record whether a fixed finding is fixed in this build")
    a.add_argument("finding")
    a.add_argument("--result", required=True, choices=("verified", "reopened"))
    a.add_argument("--job")
    a.add_argument("--audit")
    a.add_argument("--note", default="")
    a.add_argument("--evidence", action="append", default=[])
    a = asub.add_parser("triage", help="group findings into a root cause with one fix task, or mark them")
    for flag in ("--job", "--audit", "--group", "--title", "--task", "--root-cause", "--duplicate", "--propose-wont-fix"):
        a.add_argument(flag)
    a.add_argument("--severity", choices=audits.SEVERITIES)
    a.add_argument("--note", default="")
    a = asub.add_parser("decide", help="a person's decision on a proposed wont-fix")
    a.add_argument("finding")
    group = a.add_mutually_exclusive_group(required=True)
    group.add_argument("--wont-fix", action="store_true")
    group.add_argument("--reopen", action="store_true")
    a.add_argument("--note", default="")
    a.add_argument("--audit")
    asub.add_parser("requeue", help="give a parked or finished audit job another run").add_argument("job")
    asub.add_parser("reconcile", help="mark findings fixed from landed trailers")
    a = asub.add_parser("report", help="write the audit's report and print its numbers")
    a.add_argument("--audit")
    a.add_argument("--json", action="store_true")
    p = add("team", cmd_team, "a shared board for a team of agents: work, agreed updates and feedback")
    p.add_argument("--socket", help=f"the board's socket or ssh://host[/path] (default: ${team.SOCKET_ENV})")
    p.add_argument("--json", action="store_true", help="with pulse: print JSON instead of the readable summary")
    p.add_argument("--once", action="store_true", help="with connect: run one round and stop")
    p.add_argument("--dry-run", action="store_true", help="with connect: read, print what would be done, and change nothing")
    p.add_argument("verb", help="serve, start, finish, board, history, add, take, note, hand, ask, done, validate, refute, confirm, "
                                "reopen, draft, agree, object, revise, withdraw, pick, respond; for a connector: add, "
                                "outside-note, outside-close, outside-log; connect mbr <settings.toml> runs the Move Big "
                                "Rocks connector; see the team board section of the README")
    p.add_argument("args", nargs="*", metavar="name=value")
    p = add("dashboard", cmd_dashboard, "serve the control room page")
    p.add_argument("--host")
    p.add_argument("--port", type=int)
    p = add("serve", cmd_serve, "serve the multi-machine HTTP coordinator API (/v1/*)")
    p.add_argument("--bind", help="bind address host:port (default: [coordinator] bind)")
    p.add_argument("--tls-terminated", action="store_true", help="allow non-private bind behind an HTTPS reverse proxy")
    add("coordinator-rpc", cmd_coordinator_rpc, "handle one framed coordinator JSON RPC call on stdin (used over SSH)")
    add("flush", cmd_flush, "replay any spooled task/audit completions saved while offline").add_argument("--json", action="store_true")
    p = add("host", cmd_host, "register, inspect, drain or revoke remote worker hosts")
    hsub = p.add_subparsers(dest="host_cmd", required=True)
    ha = hsub.add_parser("add", help="register a remote worker host and print its bearer token once")
    ha.add_argument("host_id")
    ha.add_argument("--tags", action="append", help="comma-separated capability tags, e.g. macos,arm64,xcode")
    ha.add_argument("--can-land", action="store_true", help="allow this host to run post-rebase platform landings")
    ha.add_argument("--json", action="store_true")
    hsub.add_parser("list", help="list registered worker hosts and their live status").add_argument("--json", action="store_true")
    ht = hsub.add_parser("tags", help="set capability tags for a host")
    ht.add_argument("host_id")
    ht.add_argument("tags", help="comma-separated tags")
    ht.add_argument("--unpin", action="store_true", help="allow the host's own workboard.toml tags to update this list")
    hsub.add_parser("drain", help="stop new authoring/audit claims on one host").add_argument("host_id")
    hsub.add_parser("resume", help="undo `workboard host drain`").add_argument("host_id")
    hsub.add_parser("allow-land", help="authorize a trusted host for delegated platform landings").add_argument("host_id")
    hsub.add_parser("deny-land", help="remove delegated landing authorization").add_argument("host_id")
    hsub.add_parser("rotate-token", help="issue a new bearer token for a host").add_argument("host_id")
    hsub.add_parser("revoke", help="revoke a host's token and reclaim its active leases").add_argument("host_id")
    p = add("pull-team", cmd_pull_team, "queue actionable chores and validated findings from the operational team board")
    p.add_argument("--item", type=int, help="pull one specific team board item id")
    p.add_argument("--requires", action="append", default=[], help="capability tags required for queued tasks")
    p.add_argument("--socket", help="team board socket or ssh://host/path (default: [team_board] socket)")
    p.add_argument("--json", action="store_true")
    return top


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        return int(args.fn(args) or 0)
    except (config.ConfigError, tasks.TaskError, audits.AuditError,
            coordinator.CoordinatorError, coordinator.CoordinatorTransportError,
            ValueError, KeyError, RuntimeError) as exc:
        print(f"workboard: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
