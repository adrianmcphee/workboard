"""SQLite storage: tasks, attempts, an append-only event log and worker registry."""
from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
import time
from typing import Iterator

from .config import Config

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
  task_id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  branch TEXT NOT NULL,
  priority INTEGER NOT NULL DEFAULT 100,
  harness_pref TEXT,
  lease_min INTEGER NOT NULL,
  paths_json TEXT NOT NULL DEFAULT '[]',
  depends_json TEXT NOT NULL DEFAULT '[]',
  requires_json TEXT NOT NULL DEFAULT '[]',
  brief_path TEXT NOT NULL,
  source TEXT NOT NULL DEFAULT 'file',
  status TEXT NOT NULL DEFAULT 'BLOCKED',
  attempts INTEGER NOT NULL DEFAULT 0,
  lease_owner TEXT,
  lease_host TEXT,
  lease_harness TEXT,
  lease_token TEXT,
  lease_pid INTEGER,
  claimed_at REAL,
  heartbeat_expires_at REAL,
  deadline_at REAL,
  author_harness TEXT,
  avoid_harness TEXT,
  candidate_sha TEXT,
  wip_sha TEXT,
  notes_text TEXT NOT NULL DEFAULT '',
  takeover_text TEXT NOT NULL DEFAULT '',
  team_item INTEGER,
  landed_sha TEXT,
  landed_at REAL,
  reason TEXT,
  updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS attempts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT NOT NULL,
  role TEXT NOT NULL,
  harness TEXT NOT NULL,
  worker TEXT NOT NULL,
  host TEXT NOT NULL DEFAULT '',
  started_at REAL NOT NULL,
  ended_at REAL,
  outcome TEXT,
  reason TEXT
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  at REAL NOT NULL,
  actor TEXT NOT NULL,
  kind TEXT NOT NULL,
  task_id TEXT,
  detail TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS harness_state (
  harness TEXT PRIMARY KEY,
  cooldown_until REAL NOT NULL DEFAULT 0,
  last_error TEXT
);
CREATE TABLE IF NOT EXISTS workers (
  worker_id TEXT PRIMARY KEY,
  harness TEXT NOT NULL,
  slot INTEGER NOT NULL,
  pid INTEGER NOT NULL,
  started_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS audits (
  audit_id TEXT PRIMARY KEY,
  sha TEXT NOT NULL UNIQUE,
  build_id TEXT,
  quick INTEGER NOT NULL DEFAULT 0,
  worktree TEXT NOT NULL,
  scope_json TEXT NOT NULL,
  status TEXT NOT NULL,
  opened_at REAL NOT NULL,
  closed_at REAL
);
CREATE TABLE IF NOT EXISTS audit_jobs (
  job_id TEXT PRIMARY KEY,
  audit_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  subject TEXT NOT NULL,
  title TEXT NOT NULL,
  brief_path TEXT NOT NULL,
  evidence_dir TEXT NOT NULL,
  resource TEXT,
  requires_json TEXT NOT NULL DEFAULT '[]',
  avoid_harness TEXT,
  status TEXT NOT NULL,
  lease_min INTEGER NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0,
  lease_owner TEXT,
  lease_host TEXT,
  lease_harness TEXT,
  lease_token TEXT,
  lease_pid INTEGER,
  claimed_at REAL,
  heartbeat_expires_at REAL,
  deadline_at REAL,
  finished_by TEXT,
  finished_at REAL,
  reason TEXT,
  updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS findings (
  finding_id TEXT PRIMARY KEY,
  seq INTEGER NOT NULL UNIQUE,
  fingerprint TEXT NOT NULL,
  audit_id TEXT NOT NULL,
  job_id TEXT,
  task_id TEXT NOT NULL,
  refs_json TEXT NOT NULL DEFAULT '[]',
  step TEXT,
  severity TEXT NOT NULL,
  title TEXT NOT NULL,
  repro TEXT NOT NULL,
  expected TEXT NOT NULL,
  reference TEXT,
  state TEXT NOT NULL,
  root_cause TEXT,
  fix_task TEXT,
  fixed_sha TEXT,
  regression_json TEXT,
  verified_audit TEXT,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS findings_fingerprint ON findings (fingerprint);
CREATE TABLE IF NOT EXISTS finding_notes (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  finding_id TEXT NOT NULL,
  audit_id TEXT,
  job_id TEXT,
  actor TEXT NOT NULL,
  kind TEXT NOT NULL,
  note TEXT NOT NULL DEFAULT '',
  evidence_json TEXT NOT NULL DEFAULT '[]',
  commit_sha TEXT,
  at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS root_causes (
  rc_id TEXT PRIMARY KEY,
  seq INTEGER NOT NULL UNIQUE,
  audit_id TEXT NOT NULL,
  title TEXT NOT NULL,
  severity TEXT NOT NULL,
  task_id TEXT NOT NULL,
  fix_task TEXT,
  generation INTEGER NOT NULL DEFAULT 1,
  created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS review_rejections (
  task_id TEXT NOT NULL,
  candidate_sha TEXT NOT NULL,
  at REAL NOT NULL,
  PRIMARY KEY (task_id, candidate_sha)
);
CREATE TABLE IF NOT EXISTS directives (
  directive_id TEXT PRIMARY KEY,
  seq INTEGER NOT NULL UNIQUE,
  active INTEGER NOT NULL DEFAULT 1,
  created_at REAL NOT NULL,
  expires_at REAL,
  cleared_at REAL,
  scope_harness TEXT,
  scope_role TEXT,
  scope_task TEXT,
  mode TEXT NOT NULL,
  message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS directives_active ON directives (active, seq);
CREATE TABLE IF NOT EXISTS activity_sessions (
  name TEXT PRIMARY KEY,
  created_at REAL NOT NULL,
  last_seen_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS activity_jobs (
  id TEXT PRIMARY KEY,
  session TEXT NOT NULL REFERENCES activity_sessions(name),
  parent_id TEXT REFERENCES activity_jobs(id),
  host TEXT NOT NULL,
  harness TEXT NOT NULL,
  task TEXT NOT NULL,
  cwd TEXT NOT NULL,
  head TEXT,
  argv_json TEXT NOT NULL,
  pid INTEGER,
  started_at REAL NOT NULL,
  heartbeat_at REAL NOT NULL,
  finished_at REAL,
  exit_code INTEGER
);
CREATE INDEX IF NOT EXISTS activity_jobs_started ON activity_jobs(started_at);
CREATE TABLE IF NOT EXISTS activity_messages (
  id TEXT PRIMARY KEY,
  session TEXT NOT NULL REFERENCES activity_sessions(name),
  body TEXT NOT NULL,
  sent_at REAL NOT NULL,
  acknowledged_at REAL
);
CREATE INDEX IF NOT EXISTS activity_messages_session ON activity_messages(session, sent_at);
CREATE TABLE IF NOT EXISTS active_builds (
  build_id TEXT PRIMARY KEY,
  pid INTEGER NOT NULL,
  pgid INTEGER NOT NULL,
  slot TEXT NOT NULL DEFAULT '',
  worker TEXT NOT NULL DEFAULT '',
  harness TEXT NOT NULL DEFAULT '',
  role TEXT NOT NULL DEFAULT '',
  task_id TEXT NOT NULL DEFAULT '',
  cwd TEXT NOT NULL DEFAULT '',
  cmd TEXT NOT NULL DEFAULT '',
  started_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS hosts (
  host_id TEXT PRIMARY KEY,
  token_hash TEXT,
  tags_json TEXT NOT NULL DEFAULT '[]',
  tags_pinned INTEGER NOT NULL DEFAULT 0,
  can_land INTEGER NOT NULL DEFAULT 0,
  draining INTEGER NOT NULL DEFAULT 0,
  revoked INTEGER NOT NULL DEFAULT 0,
  harnesses_json TEXT NOT NULL DEFAULT '{}',
  slots_json TEXT NOT NULL DEFAULT '{}',
  target_slots_json TEXT NOT NULL DEFAULT '{}',
  usage_json TEXT NOT NULL DEFAULT '{}',
  compile_json TEXT NOT NULL DEFAULT '{}',
  active_builds_json TEXT NOT NULL DEFAULT '[]',
  load REAL NOT NULL DEFAULT 0,
  cores INTEGER,
  free_gib REAL NOT NULL DEFAULT 0,
  last_seen_at REAL,
  created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS lease_receipts (
  token TEXT PRIMARY KEY,
  response_json TEXT NOT NULL,
  at REAL NOT NULL
);
"""

MIGRATIONS: tuple[tuple[str, str, str], ...] = (
    ("tasks", "requires_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("tasks", "lease_host", "TEXT"),
    ("tasks", "wip_sha", "TEXT"),
    ("tasks", "notes_text", "TEXT NOT NULL DEFAULT ''"),
    ("tasks", "takeover_text", "TEXT NOT NULL DEFAULT ''"),
    ("tasks", "team_item", "INTEGER"),
    ("attempts", "host", "TEXT NOT NULL DEFAULT ''"),
    ("audit_jobs", "requires_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("audit_jobs", "lease_host", "TEXT"),
)

OPEN_STATUSES = ("BLOCKED", "READY", "CLAIMED", "AWAITING_REVIEW", "REVIEWING", "LANDING", "NEEDS_TAKEOVER", "NEEDS_TRIAGE")
IN_FLIGHT = ("CLAIMED", "AWAITING_REVIEW", "REVIEWING", "LANDING", "NEEDS_TAKEOVER")


def connect(cfg: Config) -> sqlite3.Connection:
    return connect_database(cfg.db)


def connect_database(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=60.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=60000")
    conn.executescript(SCHEMA)
    _migrate(conn)
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    cols_by_table: dict[str, set[str]] = {}
    for table, column, spec in MIGRATIONS:
        if table not in cols_by_table:
            cols_by_table[table] = {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if column not in cols_by_table[table]:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {spec}")
            cols_by_table[table].add(column)


@contextmanager
def write(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """One immediate transaction: every state change commits or rolls back as a unit."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def event(conn: sqlite3.Connection, actor: str, kind: str, task_id: str | None = None, detail: str = "",
          now: float | None = None) -> None:
    conn.execute("INSERT INTO events (at, actor, kind, task_id, detail) VALUES (?,?,?,?,?)",
                 (now or time.time(), actor, kind, task_id, detail[:2000]))


def get_meta(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT INTO meta (key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (key, value))


def loads(text: str | None) -> list[str]:
    try:
        value = json.loads(text or "[]")
        return [str(v) for v in value] if isinstance(value, list) else []
    except ValueError:
        return []


def loads_dict(text: str | None) -> dict[str, object]:
    try:
        value = json.loads(text or "{}")
        return dict(value) if isinstance(value, dict) else {}
    except ValueError:
        return {}
