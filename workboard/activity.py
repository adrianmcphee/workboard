"""Record foreground jobs and the operator inbox for local sessions."""
from __future__ import annotations

import getpass
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import time
import uuid

from . import store

SESSION_ENV = "WORKBOARD_SESSION"
JOB_ENV = "WORKBOARD_JOB"
HEARTBEAT_S = 5
STALE_S = 30
SECRET_OPTIONS = {"--password", "--token", "--api-key", "--secret", "--client-secret", "--authorization"}


def recorded_arguments(command: list[str], private: bool) -> list[str]:
    if private:
        return []
    result = []
    hide_next = False
    for arg in command:
        option, equals, _ = arg.partition("=")
        secret = option.lower() in SECRET_OPTIONS
        result.append("[redacted]" if hide_next else f"{option}=[redacted]" if secret and equals else arg)
        hide_next = secret and not equals
    return result


def _head(cwd: Path) -> str | None:
    result = subprocess.run(["git", "rev-parse", "--verify", "HEAD"], cwd=cwd,
                            capture_output=True, text=True, check=False)
    return result.stdout.strip() if result.returncode == 0 else None


def run(conn: sqlite3.Connection, command: list[str], *, cwd: Path, root: Path, session: str = "",
        harness: str = "", task: str = "", private: bool = False) -> int:
    if not command:
        raise ValueError("supply a command after --")
    if not cwd.is_dir():
        raise ValueError(f"working directory does not exist: {cwd}")

    session = session or os.environ.get(SESSION_ENV) or getpass.getuser()
    harness = harness or os.environ.get("WORKBOARD_HARNESS", "")
    task = task or os.environ.get("WORKBOARD_TASK", "")
    job_id = uuid.uuid4().hex
    parent_id = os.environ.get(JOB_ENV)
    now = time.time()
    head = _head(cwd)
    with store.write(conn):
        conn.execute(
            """INSERT INTO activity_sessions VALUES (?,?,?)
               ON CONFLICT(name) DO UPDATE SET last_seen_at=excluded.last_seen_at""",
            (session, now, now),
        )
        if parent_id and not conn.execute(
            "SELECT 1 FROM activity_jobs WHERE id=? AND session=?", (parent_id, session)
        ).fetchone():
            parent_id = None
        conn.execute(
            """INSERT INTO activity_jobs
               (id,session,parent_id,host,harness,task,cwd,head,argv_json,started_at,heartbeat_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (job_id, session, parent_id, socket.gethostname(), harness, task, str(cwd), head,
             json.dumps(recorded_arguments(command, private)), now, now),
        )

    env = {**os.environ, SESSION_ENV: session, JOB_ENV: job_id,
           "WORKBOARD_HARNESS": harness, "WORKBOARD_TASK": task, "WORKBOARD_ROOT": str(root)}
    code = None
    process = None
    try:
        process = subprocess.Popen(command, cwd=cwd, env=env)
        conn.execute("UPDATE activity_jobs SET pid=? WHERE id=?", (process.pid, job_id))
        while True:
            try:
                code = process.wait(timeout=HEARTBEAT_S)
                break
            except subprocess.TimeoutExpired:
                conn.execute("UPDATE activity_jobs SET heartbeat_at=? WHERE id=?", (time.time(), job_id))
    except KeyboardInterrupt:
        if process is not None:
            try:
                code = process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass
        return 130
    except OSError as exc:
        code = 127 if isinstance(exc, FileNotFoundError) else 126
        print(f"workboard: cannot start command: {exc.strerror}", file=sys.stderr)
    finally:
        if code is not None:
            now = time.time()
            with store.write(conn):
                conn.execute("UPDATE activity_jobs SET finished_at=?,exit_code=? WHERE id=?", (now, code, job_id))
                conn.execute("UPDATE activity_sessions SET last_seen_at=? WHERE name=?", (now, session))
    assert code is not None
    return 128 - code if code < 0 else code


def jobs(conn: sqlite3.Connection, *, session: str | None, active: bool) -> list[dict[str, object]]:
    rows = conn.execute(
        """SELECT j.* FROM activity_jobs j
           WHERE (? IS NULL OR j.session=?) AND (?=0 OR j.finished_at IS NULL)
           ORDER BY j.started_at DESC LIMIT ?""",
        (session, session, int(active), -1 if active else 100),
    )
    now = time.time()
    result = []
    for row in rows:
        job = dict(row)
        job["argv"] = json.loads(job.pop("argv_json"))
        if job["finished_at"] is not None:
            job["state"] = "exited"
        elif now - job["heartbeat_at"] > STALE_S:
            job["state"] = "unknown"
        else:
            job["state"] = "running" if job["pid"] is not None else "starting"
        result.append(job)
    return result


def _require_session(conn: sqlite3.Connection, session: str) -> None:
    if not conn.execute("SELECT 1 FROM activity_sessions WHERE name=?", (session,)).fetchone():
        raise ValueError(f"unknown session: {session}")


def send(conn: sqlite3.Connection, session: str, body: str) -> str:
    if not body.strip():
        raise ValueError("message is empty")
    message_id = uuid.uuid4().hex
    with store.write(conn):
        _require_session(conn, session)
        conn.execute("INSERT INTO activity_messages (id,session,body,sent_at) VALUES (?,?,?,?)",
                     (message_id, session, body, time.time()))
    return message_id


def inbox(conn: sqlite3.Connection, session: str, *, include_acknowledged: bool = False) -> list[dict[str, object]]:
    _require_session(conn, session)
    return [dict(row) for row in conn.execute(
        """SELECT * FROM activity_messages WHERE session=? AND (? OR acknowledged_at IS NULL)
           ORDER BY sent_at,id""", (session, int(include_acknowledged)),
    )]


def acknowledge(conn: sqlite3.Connection, session: str, message_id: str) -> None:
    with store.write(conn):
        result = conn.execute(
            """UPDATE activity_messages SET acknowledged_at=COALESCE(acknowledged_at,?)
               WHERE id=? AND session=?""", (time.time(), message_id, session),
        )
        if not result.rowcount:
            raise ValueError(f"message {message_id} does not belong to session {session}")


def run_remote(client, command: list[str], *, cwd: Path, root: Path, session: str = "",
               harness: str = "", task: str = "", private: bool = False) -> int:
    """Run a foreground command on a worker host while recording heartbeats and exit on the coordinator."""
    if not command:
        raise ValueError("supply a command after --")
    if not cwd.is_dir():
        raise ValueError(f"working directory does not exist: {cwd}")
    session = session or os.environ.get(SESSION_ENV) or getpass.getuser()
    harness = harness or os.environ.get("WORKBOARD_HARNESS", "")
    task = task or os.environ.get("WORKBOARD_TASK", "")
    job_id = uuid.uuid4().hex
    parent_id = os.environ.get(JOB_ENV)
    head = _head(cwd)
    client.call("activity.job_start", {
        "id": job_id, "session": session, "parent_id": parent_id, "harness": harness,
        "task": task, "cwd": str(cwd), "head": head,
        "argv": recorded_arguments(command, private),
    })
    env = {**os.environ, SESSION_ENV: session, JOB_ENV: job_id,
           "WORKBOARD_HARNESS": harness, "WORKBOARD_TASK": task, "WORKBOARD_ROOT": str(root)}
    code = None
    process = None
    try:
        process = subprocess.Popen(command, cwd=cwd, env=env)
        try:
            client.call("activity.job_heartbeat", {"id": job_id, "pid": process.pid})
        except Exception:
            pass
        while True:
            try:
                code = process.wait(timeout=HEARTBEAT_S)
                break
            except subprocess.TimeoutExpired:
                try:
                    client.call("activity.job_heartbeat", {"id": job_id, "pid": process.pid})
                except Exception:
                    pass
    except KeyboardInterrupt:
        if process is not None:
            try:
                code = process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass
        return 130
    except OSError as exc:
        code = 127 if isinstance(exc, FileNotFoundError) else 126
        print(f"workboard: cannot start command: {exc.strerror}", file=sys.stderr)
    finally:
        if code is not None:
            try:
                client.call("activity.job_finish", {"id": job_id, "session": session, "exit_code": code}, retries=3)
            except Exception:
                pass
    assert code is not None
    return 128 - code if code < 0 else code
