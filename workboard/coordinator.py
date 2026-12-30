"""Multi-machine coordination: host registry, per-host auth, HTTP/SSH RPC and the worker backend seam."""
from __future__ import annotations

import base64
from datetime import datetime
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from . import audits, compile_queue, control, directives, gitops, prompt, queue, store, tasks, team, usage
from .config import Config, ConfigError, HOST_ID_RE, TAG_RE

MAX_BODY_BYTES = 8 * 1024 * 1024
MAX_EVIDENCE_BYTES = 4 * 1024 * 1024
TOKEN_PREFIX = "wbh_"
HOST_TOKEN_ENV = "WORKBOARD_HOST_TOKEN"
SSH_BIN_ENV = "WORKBOARD_SSH_BIN"
SAFE_REMOTE_ROOT = re.compile(r"\A[~A-Za-z0-9/_.-]+\Z")

REST_METHODS: dict[str, str] = {
    "/v1/host": "host.sync",
    "/v1/claim": "task.claim",
    "/v1/heartbeat": "task.heartbeat",
    "/v1/author": "task.finish_author",
    "/v1/review": "task.finish_review",
    "/v1/landing/claim": "task.claim_landing",
    "/v1/landing/heartbeat": "task.heartbeat_landing",
    "/v1/landing/finish": "task.finish_landing",
    "/v1/audit/claim": "audit.claim",
    "/v1/audit/heartbeat": "audit.heartbeat",
    "/v1/audit/finish": "audit.finish",
    "/v1/audit/file": "audit.file",
    "/v1/audit/verify": "audit.verify",
    "/v1/audit/triage": "audit.triage",
    "/v1/audit/findings": "audit.findings",
    "/v1/status": "status.snapshot",
}

OPERATOR_ONLY_METHODS = frozenset({
    "control.act",
    "directive.set",
    "directive.clear",
    "fleet.drain",
    "fleet.resume",
    "fleet.finish_only",
    "fleet.landing_hold",
    "task.requeue",
    "task.cancel",
    "task.priority",
    "task.add",
})


class CoordinatorError(RuntimeError):
    """A request refused by the coordinator (auth, bad arguments or policy)."""


class CoordinatorTransportError(RuntimeError):
    """A transient network, HTTP 5xx or SSH transport failure."""


# ------------------------------------------------------------------ bind address safety

def _ip_is_private_or_vpn(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if ip.is_unspecified or ip.is_multicast:
        return False
    if ip.is_loopback or ip.is_link_local:
        return True
    if isinstance(ip, ipaddress.IPv4Address):
        cgnat = ipaddress.IPv4Network("100.64.0.0/10")
        return ip.is_private or ip in cgnat
    ula = ipaddress.IPv6Network("fc00::/7")
    return ip in ula


def parse_bind_address(bind: str) -> tuple[str, int]:
    raw = bind.strip()
    if not raw:
        raise ConfigError("set [coordinator] bind = \"127.0.0.1:8790\" (or pass --bind)")
    if raw.startswith("["):
        host, sep, rest = raw[1:].partition("]:")
        if not sep:
            raise ConfigError(f"invalid bind address {bind!r}; write IPv6 as [addr]:port")
        port_str = rest
    else:
        host, sep, port_str = raw.rpartition(":")
        if not sep or not host:
            raise ConfigError(f"invalid bind address {bind!r}; write it as host:port")
    try:
        port = int(port_str)
    except ValueError as exc:
        raise ConfigError(f"invalid port in bind address {bind!r}") from exc
    if not (0 <= port <= 65535):
        raise ConfigError(f"port {port} out of range in {bind!r}")
    return host, port


def validate_bind_address(bind: str, tls_terminated: bool = False) -> tuple[str, int]:
    """Refuse binding plain HTTP on wildcard or public internet addresses without TLS termination."""
    host, port = parse_bind_address(bind)
    if tls_terminated or host == "localhost":
        return host, port
    try:
        ips = [ipaddress.ip_address(host)]
    except ValueError:
        try:
            infos = socket.getaddrinfo(host, port or 80, type=socket.SOCK_STREAM)
            ips = [ipaddress.ip_address(info[4][0].split("%", 1)[0]) for info in infos]
        except OSError as exc:
            raise ConfigError(f"cannot resolve coordinator bind host {host!r}: {exc}") from exc
    if not ips or not all(_ip_is_private_or_vpn(ip) for ip in ips):
        raise ConfigError(
            f"refusing to bind plain HTTP coordinator on non-private address {host!r} without TLS termination; "
            "bind a loopback, LAN or VPN/Tailscale address, or put an HTTPS reverse proxy in front and set "
            "`[coordinator] tls_terminated = true`"
        )
    return host, port


# ------------------------------------------------------------------ host registry & tokens

def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _clean_tags(tags: list[str] | None) -> list[str]:
    out: list[str] = []
    for raw in tags or []:
        for part in str(raw).split(","):
            tag = part.strip().lower()
            if not tag:
                continue
            if not TAG_RE.fullmatch(tag):
                raise ValueError(f"invalid tag {part!r}; use lowercase letters, digits, dot, dash or underscore")
            if tag not in out:
                out.append(tag)
    return out


def _validate_host_id(host_id: str) -> str:
    clean = host_id.strip().lower()
    if not HOST_ID_RE.fullmatch(clean):
        raise ValueError(f"invalid host id {host_id!r}; use lowercase letters, digits, dot, dash or underscore")
    return clean


def add_host(conn: sqlite3.Connection, host_id: str, *, tags: list[str] | None = None,
             can_land: bool = False, actor: str = "cli", now: float | None = None) -> dict[str, object]:
    """Register or re-enable a remote worker host and issue a fresh per-host bearer token."""
    hid = _validate_host_id(host_id)
    clean_tags = _clean_tags(tags)
    pinned = 1 if tags is not None else 0
    raw_token = TOKEN_PREFIX + secrets.token_hex(32)
    digest = _token_hash(raw_token)
    ts = time.time() if now is None else now
    with store.write(conn):
        existing = conn.execute("SELECT host_id FROM hosts WHERE host_id=?", (hid,)).fetchone()
        if existing:
            conn.execute(
                "UPDATE hosts SET token_hash=?, tags_json=?, tags_pinned=?, can_land=?, draining=0, revoked=0 "
                "WHERE host_id=?",
                (digest, json.dumps(clean_tags), pinned, int(can_land), hid),
            )
        else:
            conn.execute(
                "INSERT INTO hosts (host_id, token_hash, tags_json, tags_pinned, can_land, created_at) "
                "VALUES (?,?,?,?,?,?)",
                (hid, digest, json.dumps(clean_tags), pinned, int(can_land), ts),
            )
        store.event(conn, actor, "host_added", None, f"{hid} tags={','.join(clean_tags) or '-'} can_land={int(can_land)}", ts)
    return {"host_id": hid, "token": raw_token, "tags": clean_tags, "can_land": can_land}


def rotate_token(conn: sqlite3.Connection, host_id: str, *, actor: str = "cli", now: float | None = None) -> str:
    hid = _validate_host_id(host_id)
    raw_token = TOKEN_PREFIX + secrets.token_hex(32)
    ts = time.time() if now is None else now
    with store.write(conn):
        cur = conn.execute("UPDATE hosts SET token_hash=?, revoked=0 WHERE host_id=?", (_token_hash(raw_token), hid))
        if cur.rowcount != 1:
            raise KeyError(f"unknown host {hid}")
        store.event(conn, actor, "host_token_rotated", None, hid, ts)
    return raw_token


def set_host_tags(conn: sqlite3.Connection, host_id: str, tags: list[str], *, pinned: bool = True,
                  actor: str = "cli", now: float | None = None) -> list[str]:
    hid = _validate_host_id(host_id)
    clean = _clean_tags(tags)
    ts = time.time() if now is None else now
    with store.write(conn):
        cur = conn.execute("UPDATE hosts SET tags_json=?, tags_pinned=? WHERE host_id=?",
                           (json.dumps(clean), int(pinned), hid))
        if cur.rowcount != 1:
            raise KeyError(f"unknown host {hid}")
        store.event(conn, actor, "host_tags", None, f"{hid} -> {','.join(clean) or '-'}", ts)
    return clean


def set_host_can_land(conn: sqlite3.Connection, host_id: str, can_land: bool, *, actor: str = "cli",
                      now: float | None = None) -> None:
    hid = _validate_host_id(host_id)
    ts = time.time() if now is None else now
    with store.write(conn):
        cur = conn.execute("UPDATE hosts SET can_land=? WHERE host_id=?", (int(can_land), hid))
        if cur.rowcount != 1:
            raise KeyError(f"unknown host {hid}")
        store.event(conn, actor, "host_can_land", None, f"{hid}={int(can_land)}", ts)


def set_host_draining(conn: sqlite3.Connection, host_id: str, draining: bool, *, actor: str = "cli",
                      now: float | None = None) -> None:
    hid = _validate_host_id(host_id)
    ts = time.time() if now is None else now
    with store.write(conn):
        cur = conn.execute("UPDATE hosts SET draining=? WHERE host_id=?", (int(draining), hid))
        if cur.rowcount != 1:
            raise KeyError(f"unknown host {hid}")
        store.event(conn, actor, "host_drain" if draining else "host_resume", None, hid, ts)


def set_host_target_slots(conn: sqlite3.Connection, host_id: str, harness: str, slots: int, *,
                          actor: str = "human", now: float | None = None) -> dict[str, int]:
    hid = _validate_host_id(host_id)
    if not 0 <= slots <= control.MAX_SLOTS:
        raise ValueError(f"slots must be 0 to {control.MAX_SLOTS}")
    ts = time.time() if now is None else now
    with store.write(conn):
        row = conn.execute("SELECT target_slots_json FROM hosts WHERE host_id=?", (hid,)).fetchone()
        if row is None:
            raise KeyError(f"unknown host {hid}")
        targets = {str(k): int(v) for k, v in store.loads_dict(row[0]).items()}  # type: ignore[arg-type]
        targets[harness] = slots
        conn.execute("UPDATE hosts SET target_slots_json=? WHERE host_id=?", (json.dumps(targets), hid))
        store.event(conn, actor, "host_slots", None, f"{hid}:{harness}={slots}", ts)
    return targets


def revoke_host(conn: sqlite3.Connection, cfg: Config, host_id: str, *, actor: str = "cli",
                now: float | None = None) -> None:
    """Revoke a worker host's token and immediately reclaim any leases it held."""
    hid = _validate_host_id(host_id)
    ts = time.time() if now is None else now
    with store.write(conn):
        cur = conn.execute("UPDATE hosts SET revoked=1, token_hash=NULL, slots_json='{}' WHERE host_id=?", (hid,))
        if cur.rowcount != 1:
            raise KeyError(f"unknown host {hid}")
        store.event(conn, actor, "host_revoked", None, hid, ts)
        queue._refresh(conn, cfg, ts)
        audits._refresh(conn, cfg, ts)


def authenticate_token(conn: sqlite3.Connection, raw_token: str) -> str:
    clean = raw_token.strip()
    if len(clean) < 32:
        raise CoordinatorError("missing or invalid host token")
    digest = _token_hash(clean)
    matched: str | None = None
    for row in conn.execute("SELECT host_id, token_hash, revoked FROM hosts WHERE token_hash IS NOT NULL").fetchall():
        if not row["revoked"] and hmac.compare_digest(str(row["token_hash"]), digest):
            matched = str(row["host_id"])
    if not matched:
        raise CoordinatorError("invalid or revoked host token")
    return matched


def read_host_token(cfg: Config) -> str:
    env_tok = os.environ.get(HOST_TOKEN_ENV, "").strip()
    if env_tok:
        return env_tok
    if cfg.coordinator_token_file is None:
        raise ConfigError("set [coordinator] token_file (or $WORKBOARD_HOST_TOKEN) for HTTP(S) coordinator access")
    try:
        token = cfg.coordinator_token_file.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise ConfigError(f"cannot read coordinator token_file {cfg.coordinator_token_file}: {exc}") from exc
    if len(token) < 32:
        raise ConfigError(f"coordinator token in {cfg.coordinator_token_file} must be at least 32 characters")
    return token


def list_hosts(conn: sqlite3.Connection, cfg: Config, now: float | None = None) -> list[dict[str, object]]:
    ts = time.time() if now is None else now
    stale_after = max(float(cfg.heartbeat_ttl_s) * 2.0, 120.0)
    out: list[dict[str, object]] = []
    for row in conn.execute("SELECT * FROM hosts ORDER BY host_id").fetchall():
        seen = float(row["last_seen_at"]) if row["last_seen_at"] is not None else None
        age_s = round(max(0.0, ts - seen)) if seen is not None else None
        slots = {str(k): int(v) for k, v in store.loads_dict(row["slots_json"]).items()}  # type: ignore[arg-type]
        targets = {str(k): int(v) for k, v in store.loads_dict(row["target_slots_json"]).items()}  # type: ignore[arg-type]
        harnesses = store.loads_dict(row["harnesses_json"])
        state = ("revoked" if row["revoked"]
                 else "draining" if row["draining"]
                 else "never_seen" if seen is None
                 else "stale" if (age_s is not None and age_s > stale_after)
                 else "online")
        out.append({
            "host_id": row["host_id"],
            "state": state,
            "tags": store.loads(row["tags_json"]),
            "tags_pinned": bool(row["tags_pinned"]),
            "can_land": bool(row["can_land"]),
            "draining": bool(row["draining"]),
            "revoked": bool(row["revoked"]),
            "harnesses": harnesses,
            "live_slots": slots,
            "target_slots": targets,
            "compile": store.loads_dict(row["compile_json"]),
            "active_builds": json.loads(row["active_builds_json"] or "[]"),
            "load": round(float(row["load"] or 0.0), 1),
            "cores": row["cores"],
            "free_gib": round(float(row["free_gib"] or 0.0), 1),
            "last_seen_at": seen,
            "age_s": age_s,
        })
    return out


def uses_handoff_refs(cfg: Config, conn: sqlite3.Connection | None = None) -> bool:
    if cfg.is_remote_worker or cfg.handoff_refs or bool(cfg.coordinator_bind):
        return True
    if conn is not None:
        return conn.execute("SELECT 1 FROM hosts WHERE revoked=0 LIMIT 1").fetchone() is not None
    return False


# ------------------------------------------------------------------ operational team board bridge

def team_announce(cfg: Config, conn: sqlite3.Connection, task_id: str, status_word: str,
                  detail: str = "", host_id: str = "") -> None:
    """Best-effort bridge: surface coding progress on `[team_board] socket` and note linked items on landing."""
    if not cfg.team_board_socket:
        return
    try:
        row = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        if row is None:
            return
        who = cfg.team_board_who or cfg.name
        summary = f"{row['title']} ({who})" + (f" — {detail}" if detail else "")
        payload: dict[str, object] = {
            "key": f"wb:{task_id}",
            "summary": summary[:280],
            "status": status_word,
            "host": host_id or str(row["lease_host"] or cfg.host_id),
            "branch": str(row["branch"] or ""),
            "paths": ", ".join(store.loads(row["paths_json"]))[:120],
        }
        if row["team_item"] is not None:
            payload["item"] = int(row["team_item"])
        team.request("working", payload, cfg.team_board_socket)
        if status_word == "landed" and row["team_item"] is not None and row["landed_sha"]:
            team.request(
                "note",
                {"item": int(row["team_item"]),
                 "text": f"Workboard landed slice {task_id} ({row['title']}) on {cfg.main} at {str(row['landed_sha'])[:12]}."},
                cfg.team_board_socket,
            )
    except Exception:
        pass


def pull_team_items(cfg: Config, conn: sqlite3.Connection, *, item_id: int | None = None,
                    requires: list[str] | None = None, actor: str = "cli") -> dict[str, object]:
    """Import actionable chores or validated findings from `[team_board] socket` into the coding queue."""
    sock = cfg.team_board_socket or os.environ.get(team.SOCKET_ENV, "")
    if not sock:
        raise ConfigError("set [team_board] socket in workboard.toml (or pass --socket / $WORKBOARD_TEAM_SOCKET)")
    pulse = team.request("pulse", {}, sock)
    existing_items = {int(r[0]) for r in conn.execute("SELECT team_item FROM tasks WHERE team_item IS NOT NULL").fetchall()}
    queued: list[str] = []
    skipped: list[int] = []
    for item in pulse.get("items") or []:  # type: ignore[union-attr]
        iid = int(item["id"])
        if item_id is not None and iid != item_id:
            continue
        if item_id is None:
            kind, step = str(item.get("kind") or ""), str(item.get("step") or "")
            if not (kind == "chore" or (kind == "finding" and step == "fix")):
                continue
        if iid in existing_items:
            skipped.append(iid)
            continue
        hist = team.request("history", {"item": iid}, sock)
        slug = re.sub(r"[^a-z0-9]+", "-", str(item.get("title") or "item").lower()).strip("-")[:36] or "work"
        tid = f"team-{iid}-{slug}".rstrip("-")[:64]
        if conn.execute("SELECT 1 FROM tasks WHERE task_id=?", (tid,)).fetchone():
            tid = f"team-{iid}"
        notes_lines = [
            f"- `{entry.get('member', '?')}` ({entry.get('action', '')}): {entry.get('body', '')}"
            for entry in reversed((hist.get("timeline") or [])[:15])  # type: ignore[index]
            if isinstance(entry, dict) and entry.get("body")
        ]
        brief = (
            f"## Outcome\n\nResolve operational team board item #{iid} ({item.get('kind')}): {item.get('title')}.\n\n"
            + (f"Next step on team board: {item.get('next')}\n\n" if item.get("next") else "")
            + ("## Team board history\n\n" + "\n".join(notes_lines) + "\n\n" if notes_lines else "")
            + "## Acceptance\n\n- Deliver the fix or change described above with a deterministic regression test.\n"
        )
        prio = 1000 if item.get("kind") == "finding" else 200
        tasks.add(conn, cfg, tid, str(item.get("title") or tid), brief, priority=prio,
                  requires=requires, team_item=iid, actor=actor)
        queued.append(tid)
        existing_items.add(iid)
    return {"queued": queued, "skipped_existing": skipped}


# ------------------------------------------------------------------ fleet usage & slots aggregation

def fleet_slots(conn: sqlite3.Connection, cfg: Config, now: float | None = None) -> dict[str, int]:
    """Total live worker slots per harness across local workers and fresh remote hosts."""
    ts = time.time() if now is None else now
    out: dict[str, int] = {}
    for row in conn.execute("SELECT harness, pid FROM workers").fetchall():
        if queue.pid_alive(row["pid"]):
            out[row["harness"]] = out.get(row["harness"], 0) + 1
    cutoff = ts - max(float(cfg.heartbeat_ttl_s) * 2.0, 120.0)
    for hrow in conn.execute("SELECT slots_json FROM hosts WHERE revoked=0 AND last_seen_at>=?", (cutoff,)).fetchall():
        for h_name, count in store.loads_dict(hrow[0]).items():
            out[h_name] = out.get(h_name, 0) + int(count or 0)  # type: ignore[arg-type]
    return out


def fleet_usage_snapshot(cfg: Config, conn: sqlite3.Connection, now: float | None = None) -> dict[str, object]:
    ts = time.time() if now is None else now
    local = usage.snapshot(cfg, now=ts)
    cutoff = ts - usage.STALE_S
    host_usages = [
        {"host_id": str(r["host_id"]), "usage": store.loads_dict(r["usage_json"])}
        for r in conn.execute("SELECT host_id, usage_json FROM hosts WHERE revoked=0 AND last_seen_at>=?",
                              (cutoff,)).fetchall()
    ]
    return usage.merge_fleet(cfg, local, host_usages, now=ts) if host_usages else local


def fleet_claim_verdict(cfg: Config, conn: sqlite3.Connection, harness: str, host_id: str = "",
                        account: str = "", now: float | None = None) -> dict[str, object] | None:
    ts = time.time() if now is None else now
    try:
        snap = fleet_usage_snapshot(cfg, conn, now=ts)
        slots_by_h = fleet_slots(conn, cfg, now=ts)
        h_cfg = cfg.harnesses.get(harness)
        acc = account or (h_cfg.account if h_cfg and h_cfg.account else "") or (f"{host_id}:{harness}" if host_id else harness)
        # Sum active coding and live slots across all harnesses sharing this subscription account.
        shared_harnesses = {harness}
        for name, item_cfg in cfg.harnesses.items():
            if (item_cfg.account or name) == acc:
                shared_harnesses.add(name)
        cutoff = ts - max(float(cfg.heartbeat_ttl_s) * 2.0, 120.0)
        for hrow in conn.execute("SELECT host_id, harnesses_json FROM hosts WHERE revoked=0 AND last_seen_at>=?",
                                 (cutoff,)).fetchall():
            for name, meta in store.loads_dict(hrow["harnesses_json"]).items():
                h_acc = (meta.get("account") if isinstance(meta, dict) else None) or f"{hrow['host_id']}:{name}"
                if h_acc == acc:
                    shared_harnesses.add(name)
        marks = ",".join("?" * len(shared_harnesses))
        active_coding = conn.execute(
            f"SELECT COUNT(*) FROM tasks WHERE status='CLAIMED' AND lease_harness IN ({marks})",
            tuple(shared_harnesses),
        ).fetchone()[0]
        total_slots = sum(slots_by_h.get(h, 0) for h in shared_harnesses)
        live_set = set(slots_by_h) | {str(a.get("account")) for a in (snap.get("accounts") or []) if isinstance(a, dict)}  # type: ignore[union-attr]
        return usage.claim_verdict(snap, harness, active_coding, total_slots, live_set, account=acc)
    except Exception:
        return None


# ------------------------------------------------------------------ coordinator RPC dispatcher

def _mirror_handoff_files(cfg: Config, task_id: str, *, notes_text: str | None = None,
                          takeover_note: str = "") -> None:
    handoff = cfg.handoff(task_id)
    if notes_text is not None and notes_text:
        (handoff / "notes.md").write_text(notes_text, encoding="utf-8")
    if takeover_note.strip():
        with open(prompt.takeover_path(cfg, task_id), "a", encoding="utf-8") as fh:
            fh.write(takeover_note.rstrip() + "\n\n")


def _rules_payload(cfg: Config) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for path in cfg.rules:
        if path.is_file():
            try:
                out.append({"name": path.name, "body": path.read_text(encoding="utf-8").strip()})
            except OSError:
                pass
    return out


class Coordinator:
    """Authoritative queue, audit and activity RPC handler on the master node."""

    def __init__(self, cfg: Config):
        self.cfg = cfg

    def _receipt(self, conn: sqlite3.Connection, token: str) -> dict[str, object] | None:
        if not token:
            return None
        row = conn.execute("SELECT response_json FROM lease_receipts WHERE token=?", (token,)).fetchone()
        return json.loads(row[0]) if row else None

    def _save_receipt(self, conn: sqlite3.Connection, token: str, response: dict[str, object], now: float) -> dict[str, object]:
        if token:
            with store.write(conn):
                conn.execute("INSERT OR REPLACE INTO lease_receipts (token, response_json, at) VALUES (?,?,?)",
                             (token, json.dumps(response), now))
                conn.execute("DELETE FROM lease_receipts WHERE at<?", (now - 7 * 86400,))
        return response

    def _resolve_host(self, conn: sqlite3.Connection, params: dict[str, object], *,
                      auth_host: str | None, trusted_ssh: bool, now: float) -> tuple[str, list[str]]:
        if not trusted_ssh:
            if not auth_host:
                raise CoordinatorError("authentication required")
            hrow = conn.execute("SELECT tags_json, revoked FROM hosts WHERE host_id=?", (auth_host,)).fetchone()
            if hrow is None or hrow["revoked"]:
                raise CoordinatorError("invalid or revoked host token")
            return auth_host, store.loads(hrow["tags_json"])
        raw_host = str(params.get("host_id") or auth_host or "ssh-client").strip().lower()
        hid = _validate_host_id(raw_host)
        reported_tags = _clean_tags(params.get("tags") if isinstance(params.get("tags"), list) else None)  # type: ignore[arg-type]
        hrow = conn.execute("SELECT tags_json, tags_pinned, revoked FROM hosts WHERE host_id=?", (hid,)).fetchone()
        if hrow is None:
            with store.write(conn):
                conn.execute(
                    "INSERT OR IGNORE INTO hosts (host_id, tags_json, tags_pinned, can_land, created_at, last_seen_at) "
                    "VALUES (?,?,0,1,?,?)",
                    (hid, json.dumps(reported_tags), now, now),
                )
                store.event(conn, "ssh", "host_auto_registered", None, f"{hid} tags={','.join(reported_tags) or '-'}", now)
            return hid, reported_tags
        if hrow["revoked"]:
            raise CoordinatorError(f"host {hid} has been revoked")
        existing_tags = store.loads(hrow["tags_json"])
        if reported_tags and not hrow["tags_pinned"] and reported_tags != existing_tags:
            with store.write(conn):
                conn.execute("UPDATE hosts SET tags_json=? WHERE host_id=?", (json.dumps(reported_tags), hid))
            return hid, reported_tags
        return hid, existing_tags or reported_tags

    def _land_master_ready(self, conn: sqlite3.Connection, actor: str) -> None:
        from . import worker
        if queue.landing_held(conn):
            return
        master_tags = set(self.cfg.effective_tags)
        use_refs = uses_handoff_refs(self.cfg, conn)
        rows = conn.execute("SELECT task_id, branch, requires_json FROM tasks "
                            "WHERE status='LANDING' ORDER BY priority DESC, updated_at").fetchall()
        for row in rows:
            req = store.loads(row["requires_json"])
            if not queue.satisfies_requires(req, master_tags):
                continue
            worker.land_task(self.cfg, conn, row["task_id"], row["branch"], actor, use_refs=use_refs)

    def dispatch(self, method: str, params: dict[str, object] | None = None, *,
                 auth_host: str | None = None, trusted_ssh: bool = False) -> dict[str, object]:
        params = params or {}
        if method in OPERATOR_ONLY_METHODS and not trusted_ssh:
            raise CoordinatorError(f"{method} requires local or SSH operator access")
        now = time.time()
        conn = store.connect(self.cfg)
        try:
            return self._handle(conn, method, params, auth_host=auth_host, trusted_ssh=trusted_ssh, now=now)
        finally:
            conn.close()

    def _handle(self, conn: sqlite3.Connection, method: str, params: dict[str, object], *,
                auth_host: str | None, trusted_ssh: bool, now: float) -> dict[str, object]:
        if method == "health":
            return {"ok": True, "project": self.cfg.name}

        if method == "status.snapshot":
            from . import dashboard
            return dashboard.snapshot(self.cfg)

        if method == "task.show":
            tid = str(params.get("task") or "")
            row = conn.execute("SELECT * FROM tasks WHERE task_id=?", (tid,)).fetchone()
            if row is None:
                raise CoordinatorError(f"unknown task {tid}")
            evs = [dict(e) for e in conn.execute("SELECT at, actor, kind, detail FROM events WHERE task_id=? ORDER BY id", (tid,))]
            return {"task": dict(row), "events": evs}

        if method == "events.list":
            limit = max(1, min(500, int(params.get("limit") or 40)))  # type: ignore[arg-type]
            rows = list(reversed(conn.execute(
                "SELECT at, actor, kind, task_id, detail FROM events ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()))
            return {"events": [dict(r) for r in rows]}

        if method == "directive.list":
            inc = bool(params.get("all"))
            return {"directives": directives.list_all(conn, include_inactive=inc, now=now),
                    "active_builds": directives.live_builds(conn, now=now)}

        if method == "directive.set":
            return directives.set_directive(
                conn, mode=str(params.get("mode") or ""), message=str(params.get("message") or ""),
                harness=str(params.get("harness") or "") or None, role=str(params.get("role") or "") or None,
                task_id=str(params.get("task") or "") or None,
                ttl_min=float(params["ttl_min"]) if params.get("ttl_min") is not None else None,  # type: ignore[arg-type]
                kill_builds=bool(params.get("kill_builds")), valid_harnesses=None, actor="remote-cli", now=now,
            )

        if method == "directive.clear":
            ids = directives.clear(conn, directive_id=str(params.get("directive_id") or "") or None,
                                   clear_all=bool(params.get("all")), actor="remote-cli", now=now)
            return {"cleared": ids}

        if method == "control.act":
            return control.run(self.cfg, conn, str(params.get("op") or ""),
                               params.get("args") if isinstance(params.get("args"), dict) else {})  # type: ignore[arg-type]

        if method in ("fleet.drain", "fleet.resume"):
            queue.set_draining(conn, method == "fleet.drain", "remote-cli")
            return {"draining": queue.draining(conn)}

        if method == "fleet.finish_only":
            queue.set_finish_only(conn, bool(params.get("on")), "remote-cli")
            return {"finish_only": queue.finish_only(conn)}

        if method == "fleet.landing_hold":
            queue.set_landing_hold(conn, bool(params.get("on")), "remote-cli")
            return {"landing_held": queue.landing_held(conn)}

        if method == "task.requeue":
            return {"status": queue.requeue(conn, str(params["task"]), actor="remote-cli", now=now)}

        if method == "task.cancel":
            tid = str(params["task"])
            queue.cancel(conn, tid, actor="remote-cli", now=now)
            team_announce(self.cfg, conn, tid, "done", "cancelled")
            return {"status": "CANCELLED"}

        if method == "task.priority":
            queue.set_priority(conn, str(params["task"]), int(params["priority"]), actor="remote-cli", now=now)  # type: ignore[arg-type]
            return {"ok": True}

        if method == "task.add":
            tid = tasks.add(
                conn, self.cfg, str(params["id"]), str(params["title"]), str(params.get("brief") or ""),
                priority=int(params.get("priority", 100)),  # type: ignore[arg-type]
                paths=[str(p) for p in (params.get("paths") or [])],  # type: ignore[union-attr]
                depends_on=[str(d) for d in (params.get("depends_on") or [])],  # type: ignore[union-attr]
                requires=[str(r) for r in (params.get("requires") or [])],  # type: ignore[union-attr]
                team_item=int(params["team_item"]) if params.get("team_item") is not None else None,  # type: ignore[arg-type]
                actor="remote-cli", now=now,
            )
            queue.refresh(conn, self.cfg, now=now)
            return {"task_id": tid}

        # Worker & activity calls resolve the caller's host identity.
        host_id, host_tags = self._resolve_host(conn, params, auth_host=auth_host, trusted_ssh=trusted_ssh, now=now)

        if method == "host.sync":
            reported_tags = _clean_tags(params.get("tags") if isinstance(params.get("tags"), list) else None)  # type: ignore[arg-type]
            harnesses = params.get("harnesses") if isinstance(params.get("harnesses"), dict) else {}
            slots = {str(k): int(v) for k, v in (params.get("slots") or {}).items()} if isinstance(params.get("slots"), dict) else {}
            usage_data = params.get("usage") if isinstance(params.get("usage"), dict) else {}
            compile_data = params.get("compile") if isinstance(params.get("compile"), dict) else {}
            builds_data = params.get("active_builds") if isinstance(params.get("active_builds"), list) else []
            load = float(params.get("load") or 0.0)  # type: ignore[arg-type]
            cores = int(params["cores"]) if params.get("cores") is not None else None  # type: ignore[arg-type]
            free_gib = float(params.get("free_gib") or 0.0)  # type: ignore[arg-type]
            with store.write(conn):
                hrow = conn.execute("SELECT tags_json, tags_pinned, draining, can_land, target_slots_json FROM hosts WHERE host_id=?",
                                    (host_id,)).fetchone()
                keep_tags = store.loads(hrow["tags_json"]) if (hrow and hrow["tags_pinned"] and not trusted_ssh) else (
                    reported_tags or (store.loads(hrow["tags_json"]) if hrow else []))
                conn.execute(
                    "UPDATE hosts SET tags_json=?, harnesses_json=?, slots_json=?, usage_json=?, compile_json=?, "
                    "active_builds_json=?, load=?, cores=?, free_gib=?, last_seen_at=? WHERE host_id=?",
                    (json.dumps(keep_tags), json.dumps(harnesses), json.dumps(slots), json.dumps(usage_data),
                     json.dumps(compile_data), json.dumps(builds_data), load, cores, free_gib, now, host_id),
                )
            self._land_master_ready(conn, f"coordinator:{host_id}")
            hrow2 = conn.execute("SELECT tags_json, draining, can_land, target_slots_json FROM hosts WHERE host_id=?",
                                 (host_id,)).fetchone()
            return {
                "host_id": host_id,
                "tags": store.loads(hrow2["tags_json"]) if hrow2 else host_tags,
                "draining": bool(hrow2["draining"]) if hrow2 else False,
                "can_land": bool(hrow2["can_land"]) if hrow2 else False,
                "target_slots": {str(k): int(v) for k, v in store.loads_dict(hrow2["target_slots_json"]).items()} if hrow2 else {},  # type: ignore[arg-type]
                "directives": directives.active(conn, now=now),
            }

        if method == "task.claim":
            conn.execute("UPDATE hosts SET last_seen_at=? WHERE host_id=?", (now, host_id))
            harness = str(params.get("harness") or "")
            worker_id = str(params.get("worker") or f"{host_id}:{harness}")
            pid = int(params.get("pid") or 0)  # type: ignore[arg-type]
            account = str(params.get("account") or "")
            review_only = bool(params.get("review_only"))
            load_val = float(params["load"]) if params.get("load") is not None else 0.0  # type: ignore[arg-type]
            verdict = fleet_claim_verdict(self.cfg, conn, harness, host_id=host_id, account=account, now=now)
            claim = queue.claim(
                conn, self.cfg, harness, worker_id, pid, usage_verdict=verdict,
                review_only=review_only, load=load_val, host_id=host_id, host_tags=host_tags, now=now,
            )
            if claim.get("claimed"):
                tid, role = str(claim["task_id"]), str(claim["role"])
                try:
                    claim["brief_text"] = prompt.brief_body(Path(str(claim["brief_path"])))
                except OSError:
                    claim["brief_text"] = ""
                if not claim.get("takeover_text"):
                    tf = prompt.takeover_path(self.cfg, tid)
                    if tf.is_file():
                        claim["takeover_text"] = tf.read_text(encoding="utf-8")
                if not claim.get("notes_text"):
                    nf = self.cfg.handoff(tid) / "notes.md"
                    if nf.is_file():
                        claim["notes_text"] = nf.read_text(encoding="utf-8")
                snap = fleet_usage_snapshot(self.cfg, conn, now=now)
                claim["context_text"] = prompt.workboard_context(
                    self.cfg, conn, role, harness, int(claim["lease_min"]),  # type: ignore[arg-type]
                    usage_snap=snap, task_id=tid,
                )
                claim["rules_texts"] = _rules_payload(self.cfg)
                if role == "author":
                    team_announce(self.cfg, conn, tid, "working", f"{harness} authoring on {host_id}", host_id=host_id)
            return claim

        if method == "task.heartbeat":
            conn.execute("UPDATE hosts SET last_seen_at=? WHERE host_id=?", (now, host_id))
            tid, token = str(params.get("task_id") or ""), str(params.get("token") or "")
            row = conn.execute("SELECT status, lease_harness FROM tasks WHERE task_id=? AND lease_token=?",
                               (tid, token)).fetchone()
            role = ("author" if row and row["status"] == "CLAIMED" else "review")
            aborted = (directives.abort_directive(conn, harness=row["lease_harness"], role=role, task_id=tid, now=now)
                       if row else None)
            ok = queue.heartbeat(conn, self.cfg, tid, token, now=now)
            return {"ok": ok, "aborted": aborted, "directives": directives.active(conn, now=now)}

        if method == "task.finish_author":
            tid, token = str(params.get("task_id") or ""), str(params.get("token") or "")
            cached = self._receipt(conn, token)
            if cached is not None:
                return cached
            ok = bool(params.get("ok"))
            candidate_sha = str(params.get("candidate_sha") or "") or None
            reason = str(params.get("reason") or "")
            quota = bool(params.get("quota"))
            aborted = bool(params.get("aborted"))
            wip_sha = str(params.get("wip_sha") or "") or None
            notes_text = str(params["notes_text"]) if params.get("notes_text") is not None else None
            takeover_note = str(params.get("takeover_note") or "")
            if ok:
                if not candidate_sha:
                    ok, reason = False, "missing candidate_sha"
                elif queue.is_rejected_sha(conn, tid, candidate_sha):
                    ok, reason = False, "the branch head is still the exact commit review already rejected"
                else:
                    valid, why = gitops.verify_remote_candidate(self.cfg, tid, candidate_sha)
                    if not valid:
                        ok, reason = False, why
                if not ok and not takeover_note:
                    takeover_note = f"### {datetime.now().strftime('%Y-%m-%d %H:%M')} Coordinator rejected candidate ({host_id})\n\n{reason}\n"
            status = queue.finish_author(
                conn, self.cfg, tid, token, ok=ok, candidate_sha=candidate_sha if ok else None,
                reason=reason, quota=quota, aborted=aborted, wip_sha=wip_sha,
                notes_text=notes_text, takeover_note=takeover_note, now=now,
            )
            if status is None:
                return {"status": None, "lease_lost": True}
            _mirror_handoff_files(self.cfg, tid, notes_text=notes_text if ok else None,
                                  takeover_note="" if ok else takeover_note)
            if status in ("AWAITING_REVIEW", "LANDING"):
                team_announce(self.cfg, conn, tid, "staged", f"ready for {'review' if status == 'AWAITING_REVIEW' else 'landing'}", host_id=host_id)
            if status == "LANDING":
                self._land_master_ready(conn, f"coordinator:{host_id}")
                cur = conn.execute("SELECT status FROM tasks WHERE task_id=?", (tid,)).fetchone()
                if cur:
                    status = str(cur[0])
            return self._save_receipt(conn, token, {"status": status}, now)

        if method == "task.finish_review":
            tid, token = str(params.get("task_id") or ""), str(params.get("token") or "")
            cached = self._receipt(conn, token)
            if cached is not None:
                return cached
            verdict = str(params.get("verdict") or "incomplete")
            notes = str(params.get("notes") or "")
            takeover_note = str(params.get("takeover_note") or "")
            status = queue.finish_review(conn, self.cfg, tid, token, verdict, notes,
                                         takeover_note=takeover_note, now=now)
            if status is None:
                return {"status": None, "lease_lost": True}
            if verdict == "fail" and takeover_note:
                _mirror_handoff_files(self.cfg, tid, takeover_note=takeover_note)
            if status == "LANDING":
                self._land_master_ready(conn, f"coordinator:{host_id}")
                cur = conn.execute("SELECT status FROM tasks WHERE task_id=?", (tid,)).fetchone()
                if cur:
                    status = str(cur[0])
            return self._save_receipt(conn, token, {"status": status}, now)

        if method == "task.claim_landing":
            worker_id = str(params.get("worker") or f"{host_id}:land")
            pid = int(params.get("pid") or 0)  # type: ignore[arg-type]
            return queue.claim_landing(conn, self.cfg, host_id, host_tags, worker_id, pid, now=now)

        if method == "task.heartbeat_landing":
            tid, token = str(params.get("task_id") or ""), str(params.get("token") or "")
            with store.write(conn):
                cur = conn.execute(
                    "UPDATE tasks SET heartbeat_expires_at=? WHERE task_id=? AND status='LANDING' AND lease_token=? AND deadline_at>?",
                    (now + self.cfg.heartbeat_ttl_s, tid, token, now),
                )
            return {"ok": cur.rowcount == 1}

        if method == "task.finish_landing":
            tid, token = str(params.get("task_id") or ""), str(params.get("token") or "")
            cached = self._receipt(conn, token)
            if cached is not None:
                return cached
            ok = bool(params.get("ok"))
            landed_sha = str(params.get("landed_sha") or "")
            reason = str(params.get("reason") or "")
            takeover_note = str(params.get("takeover_note") or "")
            row = conn.execute("SELECT candidate_sha FROM tasks WHERE task_id=? AND status='LANDING' AND lease_token=?",
                               (tid, token)).fetchone()
            if row is None:
                return {"status": None, "lease_lost": True}
            if ok:
                gitops.fetch(self.cfg)
                gitops.fetch_handoff_ref(self.cfg.repo, self.cfg.handoff_remote, gitops.task_ref(tid))
                cand = str(row["candidate_sha"] or "")
                if (not landed_sha
                        or gitops.git(self.cfg.repo, "cat-file", "-t", landed_sha).stdout.strip() != "commit"
                        or not gitops.is_landed(self.cfg, landed_sha)):
                    ok, reason = False, f"reported landing commit {landed_sha[:12] or '(empty)'} is not on {self.cfg.remote_main}"
                elif cand and landed_sha != cand:
                    base = gitops.git(self.cfg.repo, "merge-base", self.cfg.remote_main, cand).stdout.strip()
                    cherry = gitops.git(self.cfg.repo, "cherry", landed_sha, cand).stdout.splitlines()
                    missing_patches = any(line.startswith("+") for line in cherry)
                    if (not base or landed_sha == base or missing_patches
                            or gitops.git(self.cfg.repo, "merge-base", "--is-ancestor", base, landed_sha).returncode != 0):
                        ok, reason = False, "reported landing commit does not contain the approved candidate on main"
                if not ok and not takeover_note:
                    takeover_note = f"### {datetime.now().strftime('%Y-%m-%d %H:%M')} Delegated landing rejected ({host_id})\n\n{reason}\n"
            status = queue.finish_landing(
                conn, self.cfg, tid, token, ok=ok, landed_sha=landed_sha, reason=reason,
                takeover_note=takeover_note, actor=f"{host_id}:land", now=now,
            )
            if status == "DONE":
                try:
                    audits.reconcile(self.cfg, conn, now=now)
                except Exception as exc:
                    with store.write(conn):
                        store.event(conn, host_id, "audit_reconcile_failed", tid, str(exc)[:300], now)
                gitops.prune_handoff_refs(self.cfg, tid)
                team_announce(self.cfg, conn, tid, "landed", f"on {self.cfg.main} at {landed_sha[:12]}", host_id=host_id)
            elif takeover_note:
                _mirror_handoff_files(self.cfg, tid, takeover_note=takeover_note)
            return self._save_receipt(conn, token, {"status": status}, now)

        if method == "audit.claim":
            harness = str(params.get("harness") or "")
            worker_id = str(params.get("worker") or f"{host_id}:{harness}")
            pid = int(params.get("pid") or 0)  # type: ignore[arg-type]
            account = str(params.get("account") or "")
            verdict = fleet_claim_verdict(self.cfg, conn, harness, host_id=host_id, account=account, now=now)
            job = audits.claim(conn, self.cfg, harness, worker_id, pid, usage_verdict=verdict,
                               host_id=host_id, host_tags=host_tags, now=now)
            if job.get("claimed"):
                job["rules_texts"] = _rules_payload(self.cfg)
                job["directive_lines"] = directives.prompt_lines(conn, harness=harness, role="audit",
                                                                 task_id=str(job["job_id"]), now=now)
            return job

        if method == "audit.heartbeat":
            jid, token = str(params.get("job_id") or ""), str(params.get("token") or "")
            row = conn.execute("SELECT lease_harness FROM audit_jobs WHERE job_id=? AND lease_token=?",
                               (jid, token)).fetchone()
            aborted = (directives.abort_directive(conn, harness=row["lease_harness"], role="audit", task_id=jid, now=now)
                       if row else None)
            ok = audits.heartbeat(conn, self.cfg, jid, token, now=now)
            return {"ok": ok, "aborted": aborted, "directives": directives.active(conn, now=now)}

        if method == "audit.finish":
            jid, token = str(params.get("job_id") or ""), str(params.get("token") or "")
            cached = self._receipt(conn, token)
            if cached is not None:
                return cached
            jrow = conn.execute("SELECT evidence_dir FROM audit_jobs WHERE job_id=? AND lease_token=?",
                                (jid, token)).fetchone()
            if jrow is None:
                return {"status": None, "lease_lost": True}
            ev_dir = Path(str(jrow["evidence_dir"]))
            ev_dir.mkdir(parents=True, exist_ok=True)
            if isinstance(params.get("result_data"), dict):
                audits.result_path(ev_dir).write_text(json.dumps(params["result_data"], indent=2), encoding="utf-8")
            if params.get("checkout_patch"):
                patch_file = ev_dir / f"remote-checkout-changes-{host_id}-{datetime.now().strftime('%Y%m%d-%H%M%S')}.patch"
                patch_file.write_text(str(params["checkout_patch"]), encoding="utf-8")
            status = audits.finish(
                conn, self.cfg, jid, token, ok=bool(params.get("ok")), reason=str(params.get("reason") or ""),
                quota=bool(params.get("quota")), aborted=bool(params.get("aborted")), now=now,
            )
            return self._save_receipt(conn, token, {"status": status}, now)

        if method == "audit.findings":
            rows = (audits.untriaged(conn) if params.get("untriaged") else conn.execute(
                "SELECT * FROM findings" + (" WHERE state=?" if params.get("state") else "") + " ORDER BY seq",
                (str(params["state"]),) if params.get("state") else (),
            ).fetchall())
            return {"findings": [dict(r) for r in rows]}

        if method == "audit.file":
            records = self._store_uploaded_evidence(conn, params.get("job"), params.get("audit"),
                                                    params.get("evidence_files"), host_id)
            return audits.file_finding(
                self.cfg, conn,
                task_id=str(params.get("task") or ""),
                severity=str(params.get("severity") or ""),
                title=str(params.get("title") or ""),
                repro=str(params.get("repro") or ""),
                expected=str(params.get("expected") or ""),
                job_id=str(params.get("job") or "") or None,
                audit_id=str(params.get("audit") or "") or None,
                refs=[str(r) for r in (params.get("refs") or [])],  # type: ignore[union-attr]
                step=str(params.get("step") or "") or None,
                reference=str(params.get("reference") or "") or None,
                evidence_records=records,
                now=now,
            )

        if method == "audit.verify":
            records = self._store_uploaded_evidence(conn, params.get("job"), params.get("audit"),
                                                    params.get("evidence_files"), host_id)
            return audits.verify(
                conn, str(params.get("finding") or ""), str(params.get("result") or ""),
                job_id=str(params.get("job") or "") or None,
                audit_id=str(params.get("audit") or "") or None,
                note=str(params.get("note") or ""),
                evidence_records=records,
                now=now,
            )

        if method == "audit.triage":
            if params.get("group"):
                ids = [f.strip() for f in str(params["group"]).split(",") if f.strip()]
                return audits.triage_group(
                    self.cfg, conn, ids,
                    title=str(params.get("title") or "") or None,
                    severity=str(params.get("severity") or "") or None,
                    task_id=str(params.get("task") or "") or None,
                    root_cause=str(params.get("root_cause") or "") or None,
                    job_id=str(params.get("job") or "") or None,
                    audit_id=str(params.get("audit") or "") or None,
                    now=now,
                )
            return audits.mark(
                conn, str(params.get("finding") or ""), str(params.get("state") or ""),
                str(params.get("note") or ""),
                job_id=str(params.get("job") or "") or None,
                audit_id=str(params.get("audit") or "") or None,
                now=now,
            )

        # Cross-host foreground jobs & session messages (`workboard run`, `jobs`, `message`)
        if method == "activity.job_start":
            session = str(params.get("session") or host_id)
            job_id = str(params.get("id") or secrets.token_hex(16))
            parent_id = str(params.get("parent_id") or "") or None
            with store.write(conn):
                conn.execute("INSERT INTO activity_sessions VALUES (?,?,?) "
                             "ON CONFLICT(name) DO UPDATE SET last_seen_at=excluded.last_seen_at",
                             (session, now, now))
                if parent_id and not conn.execute("SELECT 1 FROM activity_jobs WHERE id=? AND session=?",
                                                  (parent_id, session)).fetchone():
                    parent_id = None
                conn.execute(
                    "INSERT INTO activity_jobs (id,session,parent_id,host,harness,task,cwd,head,argv_json,pid,started_at,heartbeat_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (job_id, session, parent_id, host_id, str(params.get("harness") or ""),
                     str(params.get("task") or ""), str(params.get("cwd") or ""),
                     str(params.get("head") or "") or None, json.dumps(params.get("argv") or []),
                     int(params["pid"]) if params.get("pid") is not None else None, now, now),  # type: ignore[arg-type]
                )
            return {"id": job_id}

        if method == "activity.job_heartbeat":
            jid = str(params.get("id") or "")
            pid = int(params["pid"]) if params.get("pid") is not None else None  # type: ignore[arg-type]
            conn.execute("UPDATE activity_jobs SET heartbeat_at=?, pid=COALESCE(?, pid) WHERE id=?", (now, pid, jid))
            return {"ok": True}

        if method == "activity.job_finish":
            jid, session = str(params.get("id") or ""), str(params.get("session") or "")
            code = int(params.get("exit_code") or 0)  # type: ignore[arg-type]
            with store.write(conn):
                conn.execute("UPDATE activity_jobs SET finished_at=?, exit_code=? WHERE id=?", (now, code, jid))
                if session:
                    conn.execute("UPDATE activity_sessions SET last_seen_at=? WHERE name=?", (now, session))
            return {"ok": True}

        if method == "activity.jobs":
            from . import activity
            session_opt = str(params["session"]) if params.get("session") else None
            return {"jobs": activity.jobs(conn, session=session_opt, active=bool(params.get("active")))}

        if method == "activity.message_send":
            from . import activity
            session = str(params.get("session") or "")
            if params.get("ensure_session"):
                with store.write(conn):
                    conn.execute("INSERT INTO activity_sessions VALUES (?,?,?) "
                                 "ON CONFLICT(name) DO UPDATE SET last_seen_at=excluded.last_seen_at",
                                 (session, now, now))
            return {"id": activity.send(conn, session, str(params.get("body") or ""))}

        if method == "activity.message_inbox":
            from . import activity
            return {"messages": activity.inbox(conn, str(params.get("session") or ""),
                                               include_acknowledged=bool(params.get("all")))}

        if method == "activity.message_ack":
            from . import activity
            activity.acknowledge(conn, str(params.get("session") or ""), str(params.get("id") or ""))
            return {"ok": True}

        raise CoordinatorError(f"unknown coordinator method {method!r}")

    def _store_uploaded_evidence(self, conn: sqlite3.Connection, job_id: object, audit_id: object,
                                 files: object, host_id: str) -> list[dict[str, str]]:
        if not isinstance(files, list) or not files:
            return []
        if job_id:
            jrow = conn.execute("SELECT audit_id, evidence_dir FROM audit_jobs WHERE job_id=?", (str(job_id),)).fetchone()
            folder = Path(str(jrow["evidence_dir"])) / "uploaded" if jrow else self.cfg.state / "audits" / "uploaded"
        else:
            aid = audits.resolve_audit(conn, str(audit_id) if audit_id else None)["audit_id"]
            folder = audits.audit_dir(self.cfg, aid) / "uploaded"
        folder.mkdir(parents=True, exist_ok=True)
        records: list[dict[str, str]] = []
        for idx, item in enumerate(files):
            if not isinstance(item, dict):
                continue
            safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(str(item.get("name") or f"evidence-{idx}")).name)[:80]
            raw = base64.b64decode(str(item.get("b64") or "").encode("ascii"))
            if len(raw) > MAX_EVIDENCE_BYTES:
                raise CoordinatorError(f"evidence file {safe_name} exceeds {MAX_EVIDENCE_BYTES} bytes")
            digest = hashlib.sha256(raw).hexdigest()
            if item.get("sha256") and str(item["sha256"]) != digest:
                raise CoordinatorError(f"evidence file {safe_name} sha256 mismatch")
            dest = folder / f"{host_id}-{digest[:10]}-{safe_name}"
            dest.write_bytes(raw)
            records.append({"path": str(dest.resolve()), "sha256": digest})
        return records


# ------------------------------------------------------------------ HTTP & SSH stdio servers

def make_http_handler(cfg: Config):
    coord = Coordinator(cfg)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return

        def _json(self, payload: object, code: int = 200) -> None:
            raw = json.dumps(payload, default=str).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _bearer_host(self) -> str:
            header = self.headers.get("Authorization") or ""
            scheme, _, token = header.partition(" ")
            if scheme.lower() != "bearer" or not token.strip():
                raise CoordinatorError("Bearer token required")
            conn = store.connect(cfg)
            try:
                return authenticate_token(conn, token)
            finally:
                conn.close()

        def do_GET(self) -> None:
            path = urlparse(self.path).path
            if path == "/v1/health":
                self._json({"ok": True, "project": cfg.name})
                return
            if path == "/v1/status":
                try:
                    auth_host = self._bearer_host()
                    self._json({"ok": True, "result": coord.dispatch("status.snapshot", {}, auth_host=auth_host)})
                except CoordinatorError as exc:
                    self._json({"ok": False, "error": str(exc)}, 403)
                return
            self._json({"ok": False, "error": "not found"}, 404)

        def do_POST(self) -> None:
            path = urlparse(self.path).path
            try:
                auth_host = self._bearer_host()
            except CoordinatorError as exc:
                self._json({"ok": False, "error": str(exc)}, 403)
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                self._json({"ok": False, "error": "invalid Content-Length"}, 400)
                return
            if length > MAX_BODY_BYTES:
                self._json({"ok": False, "error": "request body too large"}, 413)
                return
            try:
                body = json.loads(self.rfile.read(length) or b"{}") if length > 0 else {}
            except ValueError:
                self._json({"ok": False, "error": "invalid JSON"}, 400)
                return
            if not isinstance(body, dict):
                self._json({"ok": False, "error": "JSON object expected"}, 400)
                return
            if path == "/v1/rpc":
                method = str(body.get("method") or "")
                params = body.get("params") if isinstance(body.get("params"), dict) else {}
            elif path in REST_METHODS:
                method = REST_METHODS[path]
                params = body
            else:
                self._json({"ok": False, "error": f"unknown endpoint {path}"}, 404)
                return
            try:
                result = coord.dispatch(method, params, auth_host=auth_host, trusted_ssh=False)
                self._json({"ok": True, "result": result})
            except (CoordinatorError, audits.AuditError, tasks.TaskError, ValueError, KeyError) as exc:
                self._json({"ok": False, "error": str(exc)}, 400)

    return Handler


def serve_http(cfg: Config, bind: str | None = None, *, tls_terminated: bool | None = None) -> ThreadingHTTPServer:
    addr = bind or cfg.coordinator_bind
    tls_ok = cfg.coordinator_tls_terminated if tls_terminated is None else tls_terminated
    host, port = validate_bind_address(addr, tls_terminated=tls_ok)
    return ThreadingHTTPServer((host, port), make_http_handler(cfg))


def serve_stdio_rpc(cfg: Config) -> int:
    """Handle one framed JSON coordinator RPC line on stdin over SSH and print one JSON line on stdout."""
    raw = sys.stdin.buffer.read(MAX_BODY_BYTES + 2)
    if not raw:
        sys.stdout.write(json.dumps({"ok": False, "error": "empty coordinator-rpc request"}) + "\n")
        return 0
    if len(raw) > MAX_BODY_BYTES:
        sys.stdout.write(json.dumps({"ok": False, "error": "coordinator-rpc request too large"}) + "\n")
        return 0
    try:
        req = json.loads(raw.decode("utf-8"))
        if not isinstance(req, dict):
            raise ValueError("request must be a JSON object")
        method = str(req.get("method") or "")
        params = dict(req.get("params") or {})
        if req.get("host_id") and "host_id" not in params:
            params["host_id"] = req["host_id"]
        result = Coordinator(cfg).dispatch(method, params, trusted_ssh=True)
        reply: dict[str, object] = {"ok": True, "result": result}
    except (CoordinatorError, audits.AuditError, tasks.TaskError, ConfigError, ValueError, KeyError) as exc:
        reply = {"ok": False, "error": str(exc)}
    sys.stdout.write(json.dumps(reply, default=str) + "\n")
    sys.stdout.flush()
    return 0


# ------------------------------------------------------------------ client transports

_PREFERRED_URL: dict[str, tuple[str, float]] = {}
REPROBE_PRIMARY_S = 300.0


class RemoteClient:
    """Stateless JSON RPC client speaking `ssh://` stdio or `http(s)://`, with automatic roaming URL failover."""

    def __init__(self, cfg: Config, url: str | None = None, timeout_s: float = 30.0):
        self.cfg = cfg
        if url and url.strip():
            raw_list = [u.strip() for u in url.split(",") if u.strip()]
        else:
            raw_list = [u for u in [cfg.coordinator_url, *cfg.coordinator_fallback_urls] if u]
        if not raw_list:
            raise ConfigError("no [coordinator] url configured")
        self.urls = raw_list
        self.url = self.urls[0]
        self.timeout_s = timeout_s

    def _ordered_urls(self) -> list[str]:
        if len(self.urls) <= 1:
            return self.urls
        key = "|".join(self.urls)
        pref = _PREFERRED_URL.get(key)
        now = time.time()
        if pref and pref[0] in self.urls and (pref[0] == self.urls[0] or now - pref[1] < REPROBE_PRIMARY_S):
            return [pref[0], *[u for u in self.urls if u != pref[0]]]
        return list(self.urls)

    def _remember_url(self, chosen: str) -> None:
        self.url = chosen
        if len(self.urls) > 1:
            _PREFERRED_URL["|".join(self.urls)] = (chosen, time.time())

    def call(self, method: str, params: dict[str, object] | None = None, *,
             retries: int = 0, backoff_s: float = 0.25) -> dict[str, object]:
        body_params = dict(params or {})
        body_params.setdefault("host_id", self.cfg.host_id)
        attempt = 0
        while True:
            last_exc: CoordinatorTransportError | None = None
            for candidate in self._ordered_urls():
                try:
                    res = (self._call_ssh(candidate, method, body_params)
                           if candidate.startswith("ssh://")
                           else self._call_http(candidate, method, body_params))
                    self._remember_url(candidate)
                    return res
                except CoordinatorTransportError as exc:
                    last_exc = exc
            assert last_exc is not None
            if attempt >= retries:
                raise last_exc
            time.sleep(backoff_s * (2 ** min(attempt, 4)))
            attempt += 1

    def _call_http(self, base_url: str, method: str, params: dict[str, object]) -> dict[str, object]:
        token = read_host_token(self.cfg)
        endpoint = base_url.rstrip("/") + "/v1/rpc"
        payload = json.dumps({"method": method, "params": params}).encode("utf-8")
        req = Request(
            endpoint, data=payload, method="POST",
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        )
        try:
            with urlopen(req, timeout=self.timeout_s) as resp:
                raw = resp.read()
        except HTTPError as exc:
            raw_err = exc.read().decode("utf-8", errors="replace")
            if exc.code >= 500:
                raise CoordinatorTransportError(f"coordinator HTTP {exc.code}: {raw_err[:200]}") from None
            try:
                parsed_err = json.loads(raw_err)
                msg = str(parsed_err.get("error") or raw_err)
            except ValueError:
                msg = raw_err[:300] or f"HTTP {exc.code}"
            raise CoordinatorError(msg) from None
        except (URLError, TimeoutError, OSError) as exc:
            raise CoordinatorTransportError(f"cannot reach coordinator {base_url}: {exc}") from None
        try:
            reply = json.loads(raw.decode("utf-8"))
        except ValueError as exc:
            raise CoordinatorTransportError(f"invalid JSON from coordinator: {exc}") from None
        if not reply.get("ok"):
            raise CoordinatorError(str(reply.get("error") or "coordinator refused request"))
        return dict(reply.get("result") or {})

    def _call_ssh(self, ssh_url: str, method: str, params: dict[str, object]) -> dict[str, object]:
        parsed = urlparse(ssh_url)
        if parsed.scheme != "ssh" or not parsed.hostname:
            raise ConfigError(f"invalid SSH coordinator URL {ssh_url!r}; write ssh://[user@]host[:port]/path/to/project")
        target = f"{parsed.username}@{parsed.hostname}" if parsed.username else parsed.hostname
        remote_root = parsed.path or "."
        if remote_root.startswith("/~/"):
            remote_root = "~/" + remote_root[3:]
        if not SAFE_REMOTE_ROOT.fullmatch(remote_root):
            raise ConfigError(f"unsafe remote root path {remote_root!r} in {ssh_url!r}")
        ssh_bin = os.environ.get(SSH_BIN_ENV, "ssh")
        port_args = ["-p", str(parsed.port)] if parsed.port else []
        root_expr = f"$HOME/{shlex.quote(remote_root[2:])}" if remote_root.startswith("~/") else shlex.quote(remote_root)
        remote_cmd = (
            "PATH=\"$HOME/.local/bin:/usr/local/bin:$PATH\" "
            f"workboard --root {root_expr} coordinator-rpc"
        )
        payload = (json.dumps({"method": method, "params": params, "host_id": self.cfg.host_id}) + "\n").encode("utf-8")
        try:
            done = subprocess.run(
                [ssh_bin, "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=4", *port_args, target, remote_cmd],
                input=payload, capture_output=True, timeout=self.timeout_s, check=False,
            )
        except subprocess.TimeoutExpired:
            raise CoordinatorTransportError(f"SSH coordinator call to {target} timed out") from None
        except OSError as exc:
            raise CoordinatorTransportError(f"cannot start {ssh_bin}: {exc}") from None
        lines = [line for line in done.stdout.splitlines() if line.strip()]
        if not lines:
            err = done.stderr.decode("utf-8", errors="replace").strip()[-300:]
            raise CoordinatorTransportError(f"SSH coordinator on {target} returned no reply" + (f": {err}" if err else ""))
        try:
            reply = json.loads(lines[-1].decode("utf-8"))
        except ValueError as exc:
            raise CoordinatorTransportError(f"invalid JSON from SSH coordinator on {target}: {exc}") from None
        if not reply.get("ok"):
            raise CoordinatorError(str(reply.get("error") or "coordinator refused request"))
        return dict(reply.get("result") or {})


def prepare_evidence_upload(paths: list[str] | None) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for raw_path in paths or []:
        p = Path(raw_path)
        if not p.is_file():
            raise audits.AuditError(f"evidence file {raw_path} does not exist")
        data = p.read_bytes()
        if len(data) > MAX_EVIDENCE_BYTES:
            raise audits.AuditError(f"evidence file {raw_path} exceeds {MAX_EVIDENCE_BYTES} bytes")
        out.append({
            "name": p.name,
            "sha256": hashlib.sha256(data).hexdigest(),
            "b64": base64.b64encode(data).decode("ascii"),
        })
    return out


# ------------------------------------------------------------------ Worker Backend Seam

class LocalBackend:
    """In-process single-machine / master-local queue backend."""

    is_remote = False

    def __init__(self, cfg: Config, conn: sqlite3.Connection):
        self.cfg = cfg
        self.conn = conn

    def use_handoff_refs(self) -> bool:
        return uses_handoff_refs(self.cfg, self.conn)

    def register_worker(self, worker_id: str, harness: str, slot: int, pid: int) -> None:
        with store.write(self.conn):
            self.conn.execute("INSERT OR REPLACE INTO workers (worker_id, harness, slot, pid, started_at) VALUES (?,?,?,?,?)",
                              (worker_id, harness, slot, pid, time.time()))
            store.event(self.conn, worker_id, "worker_started")

    def unregister_worker(self, worker_id: str) -> None:
        with store.write(self.conn):
            self.conn.execute("DELETE FROM workers WHERE worker_id=?", (worker_id,))
            store.event(self.conn, worker_id, "worker_stopped")

    def sync_host(self, harness: str) -> dict[str, object]:
        value = store.get_meta(self.conn, f"slots:{harness}")
        target = int(value) if value else None
        return {"target_slot": target, "draining": False}

    def claim_task(self, harness: str, worker_id: str, pid: int, *, review_only: bool = False) -> dict[str, object]:
        verdict = fleet_claim_verdict(self.cfg, self.conn, harness)
        claim = queue.claim(self.conn, self.cfg, harness, worker_id, pid, usage_verdict=verdict,
                            review_only=review_only, host_tags=self.cfg.effective_tags)
        if claim.get("claimed") and claim.get("role") == "author":
            team_announce(self.cfg, self.conn, str(claim["task_id"]), "working", f"{harness} authoring")
        return claim

    def heartbeat_task(self, task_id: str, token: str) -> tuple[bool, dict[str, object] | None]:
        row = self.conn.execute("SELECT status, lease_harness FROM tasks WHERE task_id=? AND lease_token=?",
                                (task_id, token)).fetchone()
        role = "author" if row and row["status"] == "CLAIMED" else "review"
        aborted = (directives.abort_directive(self.conn, harness=row["lease_harness"], role=role, task_id=task_id)
                   if row else None)
        return queue.heartbeat(self.conn, self.cfg, task_id, token), aborted

    def finish_author(self, task_id: str, token: str, *, ok: bool, candidate_sha: str | None = None,
                      reason: str = "", quota: bool = False, aborted: bool = False,
                      wip_sha: str | None = None, notes_text: str | None = None,
                      takeover_note: str = "") -> str | None:
        status = queue.finish_author(
            self.conn, self.cfg, task_id, token, ok=ok, candidate_sha=candidate_sha, reason=reason,
            quota=quota, aborted=aborted, wip_sha=wip_sha, notes_text=notes_text, takeover_note=takeover_note,
        )
        if status in ("AWAITING_REVIEW", "LANDING"):
            team_announce(self.cfg, self.conn, task_id, "staged", f"ready for {'review' if status == 'AWAITING_REVIEW' else 'landing'}")
        return status

    def finish_review(self, task_id: str, token: str, verdict: str, notes: str = "",
                      takeover_note: str = "") -> str | None:
        return queue.finish_review(self.conn, self.cfg, task_id, token, verdict, notes, takeover_note=takeover_note)

    def claim_audit(self, harness: str, worker_id: str, pid: int) -> dict[str, object]:
        verdict = fleet_claim_verdict(self.cfg, self.conn, harness)
        return audits.claim(self.conn, self.cfg, harness, worker_id, pid, usage_verdict=verdict,
                            host_tags=self.cfg.effective_tags)

    def heartbeat_audit(self, job_id: str, token: str) -> tuple[bool, dict[str, object] | None]:
        row = self.conn.execute("SELECT lease_harness FROM audit_jobs WHERE job_id=? AND lease_token=?",
                                (job_id, token)).fetchone()
        aborted = (directives.abort_directive(self.conn, harness=row["lease_harness"], role="audit", task_id=job_id)
                   if row else None)
        return audits.heartbeat(self.conn, self.cfg, job_id, token), aborted

    def finish_audit(self, job_id: str, token: str, *, ok: bool, reason: str = "",
                     quota: bool = False, aborted: bool = False,
                     result_data: dict[str, object] | None = None, checkout_patch: str = "") -> str | None:
        return audits.finish(self.conn, self.cfg, job_id, token, ok=ok, reason=reason, quota=quota, aborted=aborted)

    def has_audit_work(self) -> bool:
        return audits.has_work(self.conn)


class RemoteBackend:
    """Stateless remote worker backend talking to the coordinator over HTTP(S) or SSH."""

    is_remote = True

    def __init__(self, cfg: Config, local_conn: sqlite3.Connection, *, finish_retries: int = 3):
        self.cfg = cfg
        self.conn = local_conn
        self.client = RemoteClient(cfg)
        self.finish_retries = finish_retries
        self.last_abort: dict[str, object] | None = None

    @property
    def _spool_path(self) -> Path:
        return self.cfg.state / "pending-rpc.json"

    def _read_spool(self) -> list[dict[str, object]]:
        try:
            data = json.loads(self._spool_path.read_text(encoding="utf-8"))
            return [x for x in data if isinstance(x, dict)] if isinstance(data, list) else []
        except (OSError, ValueError):
            return []

    def _write_spool(self, items: list[dict[str, object]]) -> None:
        self.cfg.state.mkdir(parents=True, exist_ok=True)
        if not items:
            self._spool_path.unlink(missing_ok=True)
            return
        tmp = self._spool_path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(items, indent=2), encoding="utf-8")
        tmp.replace(self._spool_path)

    def spool_rpc(self, method: str, params: dict[str, object], *, worktree: str = "",
                  include_wip: bool = False) -> None:
        """Persist a completed lease report locally when a roaming worker temporarily loses network."""
        items = self._read_spool()
        token = str(params.get("token") or "")
        items = [i for i in items if not (token and str((i.get("params") or {}).get("token") or "") == token)]  # type: ignore[union-attr]
        items.append({
            "method": method, "params": params, "worktree": worktree,
            "include_wip": include_wip, "spooled_at": time.time(),
        })
        self._write_spool(items)

    def flush_pending(self) -> dict[str, int]:
        """Replay any spooled completion reports once the coordinator (and git remote) is reachable again."""
        items = self._read_spool()
        if not items:
            return {"sent": 0, "remaining": 0}
        remaining: list[dict[str, object]] = []
        sent = 0
        for idx, item in enumerate(items):
            method = str(item.get("method") or "")
            params = dict(item.get("params") or {})
            wt_str = str(item.get("worktree") or "")
            try:
                if wt_str and Path(wt_str).is_dir():
                    tid = str(params.get("task_id") or "")
                    pushed_head, pushed_wip = gitops.push_handoff(
                        self.cfg, Path(wt_str), tid, include_wip=bool(item.get("include_wip")),
                    )
                    if params.get("ok") and pushed_head:
                        params["candidate_sha"] = pushed_head
                    elif pushed_wip:
                        params["wip_sha"] = pushed_wip
                    item["worktree"] = ""
            except Exception:
                remaining.append(item)
                remaining.extend(items[idx + 1:])
                break
            try:
                self.client.call(method, params)
                sent += 1
            except CoordinatorTransportError:
                remaining.append(item)
                remaining.extend(items[idx + 1:])
                break
            except CoordinatorError:
                # Permanent refusal (e.g. host revoked or invalid args): retire so the queue is not wedged.
                sent += 1
        self._write_spool(remaining)
        return {"sent": sent, "remaining": len(remaining)}

    def _call_or_spool(self, method: str, params: dict[str, object], *, worktree: str = "",
                       include_wip: bool = False) -> str | None:
        try:
            res = self.client.call(method, params, retries=self.finish_retries)
            return str(res["status"]) if res.get("status") else None
        except CoordinatorTransportError:
            self.spool_rpc(method, params, worktree=worktree, include_wip=include_wip)
            return "SPOOLED"

    def use_handoff_refs(self) -> bool:
        return True

    def register_worker(self, worker_id: str, harness: str, slot: int, pid: int) -> None:
        with store.write(self.conn):
            self.conn.execute("INSERT OR REPLACE INTO workers (worker_id, harness, slot, pid, started_at) VALUES (?,?,?,?,?)",
                              (worker_id, harness, slot, pid, time.time()))
        try:
            self._sync_telemetry()
        except CoordinatorTransportError:
            pass

    def unregister_worker(self, worker_id: str) -> None:
        with store.write(self.conn):
            self.conn.execute("DELETE FROM workers WHERE worker_id=?", (worker_id,))
        try:
            self._sync_telemetry()
        except Exception:
            pass

    def _local_slots(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for row in self.conn.execute("SELECT harness, pid FROM workers").fetchall():
            if queue.pid_alive(row["pid"]):
                out[row["harness"]] = out.get(row["harness"], 0) + 1
        return out

    def _sync_telemetry(self) -> dict[str, object]:
        self.flush_pending()
        harnesses_meta = {
            name: {"slots": h.slots, "account": h.account or f"{self.cfg.host_id}:{name}"}
            for name, h in self.cfg.harnesses.items()
        }
        compiling = (compile_queue.view(self.cfg.state, self.cfg.compile_slots)
                     if self.cfg.compile_slots > 0 else {"enabled": False})
        reply = self.client.call("host.sync", {
            "host_id": self.cfg.host_id,
            "tags": self.cfg.effective_tags,
            "harnesses": harnesses_meta,
            "slots": self._local_slots(),
            "usage": usage.snapshot(self.cfg),
            "compile": compiling,
            "active_builds": directives.live_builds(self.conn),
            "load": round(os.getloadavg()[0], 2),
            "cores": os.cpu_count(),
            "free_gib": round(shutil.disk_usage(self.cfg.state).free / 2**30, 1),
        })
        if isinstance(reply.get("directives"), list):
            directives.mirror_active(self.conn, reply["directives"])  # type: ignore[arg-type]
        return reply

    def sync_host(self, harness: str) -> dict[str, object]:
        local_val = store.get_meta(self.conn, f"slots:{harness}")
        local_target = int(local_val) if local_val else None
        try:
            reply = self._sync_telemetry()
            remote_targets = reply.get("target_slots") if isinstance(reply.get("target_slots"), dict) else {}
            remote_target = int(remote_targets[harness]) if harness in remote_targets else None  # type: ignore[index]
            if remote_target is not None and local_target is not None:
                eff = min(remote_target, local_target)
            else:
                eff = remote_target if remote_target is not None else local_target
            return {"target_slot": eff, "draining": bool(reply.get("draining")), "can_land": bool(reply.get("can_land"))}
        except CoordinatorTransportError:
            return {"target_slot": local_target, "draining": False, "can_land": False}

    def claim_landing(self, worker_id: str, pid: int) -> dict[str, object]:
        try:
            return self.client.call("task.claim_landing", {"worker": worker_id, "pid": pid})
        except CoordinatorTransportError:
            return {"claimed": False, "reason": "coordinator_unreachable"}

    def heartbeat_landing(self, task_id: str, token: str) -> bool:
        try:
            return bool(self.client.call("task.heartbeat_landing", {"task_id": task_id, "token": token}).get("ok", True))
        except CoordinatorTransportError:
            return True

    def finish_landing(self, task_id: str, token: str, *, ok: bool, landed_sha: str = "",
                       reason: str = "", takeover_note: str = "") -> str | None:
        return self._call_or_spool("task.finish_landing", {
            "task_id": task_id, "token": token, "ok": ok, "landed_sha": landed_sha,
            "reason": reason, "takeover_note": takeover_note,
        })

    def claim_task(self, harness: str, worker_id: str, pid: int, *, review_only: bool = False) -> dict[str, object]:
        self.last_abort = None
        h_cfg = self.cfg.harnesses[harness]
        try:
            return self.client.call("task.claim", {
                "harness": harness, "worker": worker_id, "pid": pid,
                "account": h_cfg.account or f"{self.cfg.host_id}:{harness}",
                "review_only": review_only, "load": round(os.getloadavg()[0], 2),
                "tags": self.cfg.effective_tags,
            })
        except CoordinatorTransportError:
            return {"claimed": False, "reason": "coordinator_unreachable"}

    def heartbeat_task(self, task_id: str, token: str) -> tuple[bool, dict[str, object] | None]:
        try:
            reply = self.client.call("task.heartbeat", {"task_id": task_id, "token": token})
        except CoordinatorTransportError:
            # Keep the running agent alive across a brief coordinator restart; deadline still bounds it.
            return True, None
        if isinstance(reply.get("directives"), list):
            directives.mirror_active(self.conn, reply["directives"])  # type: ignore[arg-type]
        aborted = reply.get("aborted") if isinstance(reply.get("aborted"), dict) else None
        if aborted:
            self.last_abort = aborted
        return bool(reply.get("ok")), aborted

    def finish_author(self, task_id: str, token: str, *, ok: bool, candidate_sha: str | None = None,
                      reason: str = "", quota: bool = False, aborted: bool = False,
                      wip_sha: str | None = None, notes_text: str | None = None,
                      takeover_note: str = "", deferred_worktree: str = "",
                      include_wip: bool = False) -> str | None:
        return self._call_or_spool("task.finish_author", {
            "task_id": task_id, "token": token, "ok": ok, "candidate_sha": candidate_sha,
            "reason": reason, "quota": quota, "aborted": aborted, "wip_sha": wip_sha,
            "notes_text": notes_text, "takeover_note": takeover_note,
        }, worktree=deferred_worktree, include_wip=include_wip)

    def finish_review(self, task_id: str, token: str, verdict: str, notes: str = "",
                      takeover_note: str = "") -> str | None:
        return self._call_or_spool("task.finish_review", {
            "task_id": task_id, "token": token, "verdict": verdict, "notes": notes,
            "takeover_note": takeover_note,
        })

    def claim_audit(self, harness: str, worker_id: str, pid: int) -> dict[str, object]:
        self.last_abort = None
        h_cfg = self.cfg.harnesses[harness]
        try:
            return self.client.call("audit.claim", {
                "harness": harness, "worker": worker_id, "pid": pid,
                "account": h_cfg.account or f"{self.cfg.host_id}:{harness}",
                "tags": self.cfg.effective_tags,
            })
        except CoordinatorTransportError:
            return {"claimed": False, "reason": "coordinator_unreachable"}

    def heartbeat_audit(self, job_id: str, token: str) -> tuple[bool, dict[str, object] | None]:
        try:
            reply = self.client.call("audit.heartbeat", {"job_id": job_id, "token": token})
        except CoordinatorTransportError:
            return True, None
        if isinstance(reply.get("directives"), list):
            directives.mirror_active(self.conn, reply["directives"])  # type: ignore[arg-type]
        aborted = reply.get("aborted") if isinstance(reply.get("aborted"), dict) else None
        if aborted:
            self.last_abort = aborted
        return bool(reply.get("ok")), aborted

    def finish_audit(self, job_id: str, token: str, *, ok: bool, reason: str = "",
                     quota: bool = False, aborted: bool = False,
                     result_data: dict[str, object] | None = None, checkout_patch: str = "") -> str | None:
        return self._call_or_spool("audit.finish", {
            "job_id": job_id, "token": token, "ok": ok, "reason": reason,
            "quota": quota, "aborted": aborted, "result_data": result_data,
            "checkout_patch": checkout_patch,
        })

    def has_audit_work(self) -> bool:
        return True


def backend_for(cfg: Config, conn: sqlite3.Connection) -> LocalBackend | RemoteBackend:
    return RemoteBackend(cfg, conn) if cfg.is_remote_worker else LocalBackend(cfg, conn)
