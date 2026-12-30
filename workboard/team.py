"""A board for a small team of agents that do more than write code.

One server owns the database and listens on a Unix socket. The operating system
says which account is on the other end, and the server turns that account into a
member name, so no member can write as another or as the person they work for.

Work talk stays here. What the person reads is a post: an update the team has
checked, or a reply to something they said.

A problem a member finds passes two four-eyes checks: a member other than the
finder validates it before anything is built, and a member other than the one
who fixed it confirms that it is gone. A member whose settings say
`checks = false` shares ordinary work and is never that second member.

A connector is an account that carries facts between the board and a record
kept elsewhere. It adds items, adds news to them, closes one when its record was
closed outside, and reads what members did with them. It takes no part in the
work, and it never closes a finding: for a finding the closure is only news.

What has to be looked at again and again is a duty, with an owner and a
stand-in; see duties.py.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import socket
import socketserver
import sqlite3
import subprocess
from datetime import datetime
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import struct
import sys
import threading
import time
import tomllib

from . import duties, store
from .refused import Refused

SOCKET_ENV = "WORKBOARD_TEAM_SOCKET"
DEFAULT_REMOTE_SOCKET = "/run/team/board.sock"
SAFE_REMOTE_PATH = re.compile(r"/[A-Za-z0-9._/-]+")
MAX_REQUEST = 64 * 1024
KINDS = ("incident", "support", "growth", "fix", "chore", "finding", "gap")
RESPONSES = ("answer", "do", "rule", "disagree")
WORK_STATUSES = ("working", "staged", "landed", "done")
WORK_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,79}")
PREFIX = re.compile(r"[a-z][a-z0-9]{0,15}")  # what a connector's refs start with, before the colon
MAX_REF = 200
COVERED = "already covers"        # in the refusal of a second open item for one ref; a connector reads it
CLOSED_BEFORE = "was closed before"  # in the refusal of a record a connector raises again without saying it came back
KEPT = "Its record was closed outside; the finding keeps its checks."  # the news when a connector reports such a closure
# What a connector may write in an hour by default (`connector_hourly_writes`). The number follows from the Move
# Big Rocks connector with its own defaults: a round a minute is 60 rounds an hour, and a round adds at most 5
# items (`max_new`), so it adds at most 300 an hour. Everything else it writes is about an item that is there
# already: in one round at most one line of news or one close for an item, one line with its alert names once,
# and one line when the team closed it. Records change far less often than once a round, so room for one such
# line for every item it can add, 300 more, keeps a healthy connector clear of the limit. A connector that
# repeats itself is still stopped: one that writes 20 lines in every round after 30 rounds, one that writes
# 50 after 12. A connector that reaches the limit loses nothing: the board refuses, its round fails, and it
# says the same again later.
CONNECTOR_HOURLY_WRITES = 600
# What an open finding waits for at each step, said to a member who tried something else.
WAITS = {"check": "has not been checked yet; validate or refute it first",
         "fix": "is validated and waits for a fix; take it, build from the spec, then use done",
         "confirm": "is fixed; look where the problem was seen, then use confirm or reopen"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
  id INTEGER PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL, details TEXT NOT NULL DEFAULT '', ref TEXT,
  state TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open','doing','waiting','done')),
  owner TEXT, offered_to TEXT, next TEXT NOT NULL DEFAULT '', evidence TEXT, lease_until REAL,
  created_by TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS items_one_open_ref ON items(ref) WHERE state != 'done' AND ref IS NOT NULL;
CREATE TABLE IF NOT EXISTS findings (
  item INTEGER PRIMARY KEY REFERENCES items(id), finder TEXT NOT NULL, impact TEXT NOT NULL, found_at REAL NOT NULL,
  validated_by TEXT, checked TEXT, spec TEXT, validated_at REAL, refuted_by TEXT, refuted_at REAL,
  fixed_by TEXT, fix_evidence TEXT, fixed_at REAL, reopens INTEGER NOT NULL DEFAULT 0,
  confirmed_by TEXT, confirmed_at REAL);
CREATE TABLE IF NOT EXISTS updates (
  id INTEGER PRIMARY KEY, author TEXT NOT NULL, text TEXT NOT NULL, evidence TEXT NOT NULL,
  urgent INTEGER NOT NULL, revision INTEGER NOT NULL DEFAULT 1, deadline REAL NOT NULL,
  state TEXT NOT NULL DEFAULT 'draft' CHECK (state IN ('draft','posted','withdrawn')),
  created_at REAL NOT NULL, posted_at REAL);
CREATE TABLE IF NOT EXISTS update_items (
  update_id INTEGER PRIMARY KEY REFERENCES updates(id), item INTEGER NOT NULL REFERENCES items(id));
CREATE INDEX IF NOT EXISTS updates_by_item ON update_items(item);
CREATE TABLE IF NOT EXISTS briefing_entries (update_id INTEGER PRIMARY KEY REFERENCES updates(id), day TEXT);
CREATE TABLE IF NOT EXISTS views (
  update_id INTEGER NOT NULL REFERENCES updates(id), revision INTEGER NOT NULL, member TEXT NOT NULL,
  view TEXT NOT NULL CHECK (view IN ('agree','object')), reason TEXT NOT NULL, at REAL NOT NULL,
  PRIMARY KEY (update_id, revision, member));
CREATE TABLE IF NOT EXISTS feedback (
  id INTEGER PRIMARY KEY, text TEXT NOT NULL, asked TEXT, about TEXT, owner TEXT, response TEXT, reply TEXT,
  at REAL NOT NULL, taken_at REAL, answered_at REAL);
CREATE TABLE IF NOT EXISTS rules (
  id INTEGER PRIMARY KEY, text TEXT NOT NULL, feedback_id INTEGER NOT NULL REFERENCES feedback(id),
  member TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS questions (
  id INTEGER PRIMARY KEY, item INTEGER NOT NULL REFERENCES items(id), member TEXT NOT NULL, text TEXT NOT NULL,
  options TEXT NOT NULL, answer TEXT, at REAL NOT NULL, answered_at REAL);
CREATE TABLE IF NOT EXISTS reminders (question INTEGER PRIMARY KEY REFERENCES questions(id), at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS posts (
  id INTEGER PRIMARY KEY, member TEXT NOT NULL, text TEXT NOT NULL, urgent INTEGER NOT NULL,
  about TEXT NOT NULL, at REAL NOT NULL, sent_at REAL);
CREATE TABLE IF NOT EXISTS log (
  id INTEGER PRIMARY KEY, at REAL NOT NULL, member TEXT NOT NULL, action TEXT NOT NULL,
  subject TEXT NOT NULL, body TEXT NOT NULL, outside TEXT, hash TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS history_by_item ON log(subject,id);
CREATE TABLE IF NOT EXISTS seen (member TEXT PRIMARY KEY, log_id INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS connectors (
  member TEXT PRIMARY KEY, prefix TEXT NOT NULL, first_seen REAL NOT NULL, last_call REAL);
CREATE TABLE IF NOT EXISTS closed_outside (
  item INTEGER PRIMARY KEY REFERENCES items(id), connector TEXT NOT NULL, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS active_work (
  key TEXT PRIMARY KEY, who TEXT NOT NULL, host TEXT NOT NULL DEFAULT '', summary TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'working' CHECK (status IN ('working','staged','landed','done')),
  branch TEXT NOT NULL DEFAULT '', paths TEXT NOT NULL DEFAULT '', item INTEGER,
  eta TEXT NOT NULL DEFAULT '', updated_at REAL NOT NULL, expires_at REAL NOT NULL);
CREATE TRIGGER IF NOT EXISTS log_no_update BEFORE UPDATE ON log BEGIN SELECT RAISE(ABORT, 'the log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS log_no_delete BEFORE DELETE ON log BEGIN SELECT RAISE(ABORT, 'the log is append-only'); END;
"""

# A post leaves the machine. These never belong in one.
PRIVATE = (
    ("an email address", re.compile(r"[\w.+-]+@[\w-]+\.\w")),
    ("a full postcode", re.compile(r"\b[1-9]\d{3} ?[A-Z]{2}\b")),
    ("a phone number", re.compile(r"(?<!\w)(?:\+|00)?\d(?:[ -]?\d){9,13}(?!\w)")),
    ("a credential", re.compile(r"\b(?:sk-|ghp_|github_pat_|hat_|xox[bp]-|eyJ)[\w-]{8,}|\b\d{8,10}:[\w-]{30,}")),
)


def roles(members: dict[str, dict]) -> tuple[dict[str, str], list[str], list[str]]:
    """Who carries facts (each connector and its prefix), who works, and who may check a finding.

    The relay and the connectors never work or check. A team in which fewer than two members may check is refused."""
    connectors: dict[str, str] = {}
    for name, member in members.items():
        if not isinstance(member.get("watch_incidents", False), bool):
            raise Refused(f"{name}: watch_incidents is true or false")
        if not isinstance(member.get("checks", True), bool):
            raise Refused(f"{name}: checks is true or false")
        if "connector" not in member:
            continue
        prefix = member["connector"]
        if member.get("relay"):
            raise Refused(f"{name} cannot be both the relay and a connector")
        if not isinstance(prefix, str) or not PREFIX.fullmatch(prefix):
            raise Refused(f"{name}: a connector's prefix is a short lower-case word, such as mbr")
        if f"{prefix}:" in duties.OWN_REFS:
            raise Refused(f"{name}: the board itself uses the prefix {prefix}")
        if prefix in connectors.values():
            raise Refused(f"two connectors share the prefix {prefix}, so the board cannot tell their records apart")
        connectors[name] = prefix
    workers = [name for name, member in members.items() if not member.get("relay") and name not in connectors]
    checkers = [name for name in workers if members[name].get("checks", True)]
    if len(checkers) < 2:
        raise Refused(f"fewer than two members may check findings ({'only ' + checkers[0] if checkers else 'nobody'}), "
                      "so a finding could never pass its two checks; the relay, a connector and a member with "
                      "checks = false do not count")
    return connectors, workers, checkers


MESSAGES = """SELECT p.*, COALESCE(u.item, q.item) AS item FROM posts p
              LEFT JOIN update_items u ON p.about='update '||u.update_id
              LEFT JOIN questions q ON p.about='question '||q.id """


class Team(duties.Duties):
    """Every rule of the board, over one database. `who` is always a proven identity."""

    def __init__(self, path: Path, settings: dict, clock=time.time):
        self.clock = clock
        self.members: dict[str, dict] = settings["members"]
        self.person: str = settings.get("person", "person")
        if self.person in self.members:
            raise Refused("the person cannot also be a member")
        raw_person_uid = settings.get("person_uid")
        if raw_person_uid is not None:
            if isinstance(raw_person_uid, bool) or not isinstance(raw_person_uid, int):
                raise Refused("person_uid is an integer account id")
            if any(m.get("uid") == raw_person_uid for m in self.members.values()):
                raise Refused("the person cannot share an account with a member")
        self.person_uid: int | None = raw_person_uid
        if duties.BOARD in self.members:
            raise Refused(f"no member can be called {duties.BOARD}: the board writes under that name itself")
        self.connectors, self.workers, self.checkers = roles(self.members)
        self.connector_writes = int(settings.get("connector_hourly_writes", CONNECTOR_HOURLY_WRITES))
        self.quiet_s = float(settings.get("connector_quiet_minutes", 15)) * 60
        self.length = int(settings.get("message_length", 400))
        self.open_questions = int(settings.get("open_questions", 3))
        self.lease_s = float(settings.get("lease_minutes", 60)) * 60
        self.review_s = float(settings.get("review_minutes", 10)) * 60
        self.unowned_s = float(settings.get("unowned_minutes", 30)) * 60
        self.incident_s = float(settings.get("incident_minutes", 10)) * 60
        self.remind_s = float(settings.get("remind_hours", 24)) * 3600
        self.briefing = settings.get("briefing_at", "")
        if self.briefing:
            if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", self.briefing):
                raise Refused("briefing_at needs a time like 08:30")
            try:
                self.zone = ZoneInfo(settings.get("briefing_timezone", "UTC"))
            except (ZoneInfoNotFoundError, ValueError):
                raise Refused("unknown briefing_timezone") from None
        self.daily_updates = int(settings.get("daily_updates", 6))
        self.hourly_writes = int(settings.get("hourly_writes", 60))
        self.hourly_urgent = int(settings.get("hourly_urgent", 4))
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA + duties.SCHEMA)
        with store.write(self.db):
            self._first_seen()
            self._set_duties(settings)

    def _first_seen(self) -> None:
        """Give the board a name of its own, and note when it first saw each connector under its prefix.

        The name tells two boards apart in an outside record. The time is kept across restarts, so a connector
        that never calls becomes visible; a connector whose prefix changed starts anew."""
        if not store.get_meta(self.db, "board_id"):
            store.set_meta(self.db, "board_id", secrets.token_hex(8))
        for name, prefix in self.connectors.items():
            known = self.db.execute("SELECT prefix FROM connectors WHERE member=?", (name,)).fetchone()
            if not known or known["prefix"] != prefix:
                self.db.execute("""INSERT INTO connectors (member, prefix, first_seen) VALUES (?,?,?) ON CONFLICT(member)
                                   DO UPDATE SET prefix=excluded.prefix, first_seen=excluded.first_seen, last_call=NULL""",
                                (name, prefix, self.clock()))

    # -- shared pieces

    def _log(self, who: str, action: str, subject: str, body: str = "", outside: str | None = None) -> None:
        last = self.db.execute("SELECT hash FROM log ORDER BY id DESC LIMIT 1").fetchone()
        at = self.clock()
        entry = json.dumps([last[0] if last else "", at, who, action, subject, body, outside])
        self.db.execute("INSERT INTO log (at,member,action,subject,body,outside,hash) VALUES (?,?,?,?,?,?,?)",
                        (at, who, action, subject, body, outside, hashlib.sha256(entry.encode()).hexdigest()))

    def verify_log(self) -> int:
        """Recompute the chain. Returns how many entries hold; raises at the first that does not."""
        previous, count = "", 0
        for r in self.db.execute("SELECT * FROM log ORDER BY id"):
            entry = json.dumps([previous, r["at"], r["member"], r["action"], r["subject"], r["body"], r["outside"]])
            if hashlib.sha256(entry.encode()).hexdigest() != r["hash"]:
                raise Refused(f"log entry {r['id']} was changed")
            previous, count = r["hash"], count + 1
        return count

    def _row(self, table: str, id_: int) -> sqlite3.Row:
        row = self.db.execute(f"SELECT * FROM {table} WHERE id=?", (int(id_),)).fetchone()
        if not row:
            raise Refused(f"there is no {'duty' if table == 'duties' else table.rstrip('s')} {id_}")
        return row

    @staticmethod
    def _text(value: object, what: str, limit: int = 2000) -> str:
        text = str(value or "").strip()
        if not text:
            raise Refused(f"{what} is needed")
        if len(text) > limit:
            raise Refused(f"{what} is longer than {limit} characters")
        return text

    def _public(self, value: object, what: str, limit: int) -> str:
        text = self._text(value, what, limit)
        for name, pattern in PRIVATE:
            if pattern.search(text):
                raise Refused(f"{what} contains {name}; describe it without that")
        return text

    def _post(self, who: str, text: str, about: str, urgent: bool = False) -> None:
        self.db.execute("INSERT INTO posts (member,text,urgent,about,at) VALUES (?,?,?,?,?)",
                        (who, text, int(urgent), about, self.clock()))

    def _own(self, who: str, id_: int) -> sqlite3.Row:
        item = self._row("items", id_)
        if item["state"] not in ("doing", "waiting") or item["owner"] != who:
            raise Refused(f"item {id_} is not yours; take it first")
        return item

    def _change(self, id_: int, **fields: object) -> None:
        fields["updated_at"] = self.clock()
        self.db.execute(f"UPDATE items SET {','.join(f'{k}=?' for k in fields)} WHERE id=?", (*fields.values(), id_))

    # -- work: who is doing what

    def do_add(self, who, kind, title, details="", ref=None, next="", outside=None, to=None, impact=None, again=False):
        if kind not in KINDS:
            raise Refused(f"kind is one of {', '.join(KINDS)}")
        if who == self.person and kind == "finding":
            raise Refused("a member who sees a problem adds the finding, so two members can check it; use kind=fix or kind=chore")
        if to and to not in self.workers:
            raise Refused(f"offer it to one of {', '.join(self.workers)}")
        prefix = self.connectors.get(who)
        if prefix and kind == "finding":
            raise Refused("a connector brings in records; a member who sees a problem in one adds the finding")
        if prefix and not (isinstance(ref, str) and ref.startswith(f"{prefix}:") and len(prefix) + 1 < len(ref) <= MAX_REF):
            raise Refused(f"a connector's item needs ref={prefix}:... (at most {MAX_REF} characters), so its record is known")
        if ref and str(ref).startswith(duties.OWN_REFS):
            raise Refused("the board adds those itself; say it with cannot duty=N because=..., or leave ref= out")
        if ref:
            same = self.db.execute("SELECT id, owner FROM items WHERE ref=? AND state!='done'", (ref,)).fetchone()
            if same:
                raise Refused(f"item {same['id']} {COVERED} {ref} (owner: {same['owner'] or 'nobody'})")
        if prefix and again not in (True, "yes"):  # the board remembers what the team closed, whatever the connector remembers
            before = self.db.execute("SELECT id FROM items WHERE ref=? AND state='done' ORDER BY id DESC LIMIT 1", (ref,)).fetchone()
            if before:
                raise Refused(f"item {before['id']} covered {ref} and {CLOSED_BEFORE}; add it with again=yes when the record came back")
        impact = self._impact(who, kind, details, impact, to)
        now = self.clock()
        id_ = self.db.execute(
            "INSERT INTO items (kind,title,details,ref,next,offered_to,created_by,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (kind, self._text(title, "a title", 200), str(details)[:4000], ref or None, next, to or None, who, now, now)).lastrowid
        if impact:
            self.db.execute("INSERT INTO findings (item,finder,impact,found_at) VALUES (?,?,?,?)", (id_, who, impact, now))
        self._log(who, "add", f"item {id_}", f"{title}\n{details}".strip() + (f"\nA user sees or loses: {impact}" if impact else ""), outside)
        return {"item": id_}

    def do_take(self, who, item, next):
        row = self._row("items", item)
        if row["state"] == "done":
            raise Refused(f"item {item} is done")
        if row["state"] in ("doing", "waiting") and row["owner"] != who:
            raise Refused(f"{row['owner']} has item {item}; next step: {row['next']}")
        self._second(who, item)
        plan = self._text(next, "your next step", 300)
        self._change(item, state="doing", owner=who, offered_to=None, next=plan, lease_until=self.clock() + self.lease_s)
        self._log(who, "take", f"item {item}", plan)
        return {"item": item}

    def do_note(self, who, item, text, next=None, outside=None):
        row = self._row("items", item)
        if row["state"] == "done":
            raise Refused(f"item {item} is done")
        if who == self.person and outside is not None:
            raise Refused("outside= is for a connector or a member reading outside records")
        if row["owner"] == who or next:  # a colleague adds what they saw; the next step and the lease are the owner's
            self._own(who, item)
            lease = None if row["state"] == "waiting" else self.clock() + self.lease_s
            self._change(item, next=next or row["next"], lease_until=lease)
        self._log(who, "note", f"item {item}", self._text(text, "a note"), outside)
        return {"item": item}

    def do_hand(self, who, item, to, need):
        row = self._row("items", item)
        if row["state"] == "open" and row["offered_to"] in (who, None):
            self._second(who, item)  # passing on what nobody has yet needs the same rights as taking it
        else:
            self._own(who, item)
        step, barred = self._step(self._open_finding(item))
        others = [w for w in (self.checkers if step in ("check", "confirm") else self.workers) if w not in (who, barred)]
        if to not in others:
            raise Refused(f"hand over to one of {', '.join(others)}")
        need = self._text(need, "what they need to do")
        self._change(item, state="open", owner=None, offered_to=to, next=need, lease_until=None)
        self._log(who, "hand", f"item {item}", f"to {to}: {need}")
        return {"item": item}

    def do_done(self, who, item, evidence):
        facts = self._open_finding(item)
        if self._step(facts)[0] in ("check", "confirm"):
            raise Refused(f"item {item} {WAITS[self._step(facts)[0]]}")
        self._own(who, item)
        evidence = self._text(evidence, "evidence that it is done")
        if facts:
            return self._fixed(who, facts, evidence)
        self._change(item, state="done", evidence=evidence, lease_until=None)
        self._log(who, "done", f"item {item}", evidence)
        return {"item": item}

    # -- findings: found, checked by a second member, fixed, confirmed gone by a second member

    def _impact(self, who: str, kind: str, details: object, impact: object, to: str | None) -> str | None:
        """What a user sees or loses, for a finding. It also needs evidence, and its finder cannot be asked to check it."""
        if kind != "finding":
            if impact:
                raise Refused("impact= goes with kind=finding")
            return None
        if to == who:
            raise Refused("another member has to check your finding; offer it to one of them, or to nobody")
        if to and to not in self.checkers:
            raise Refused(f"{to} does not check findings; offer it to one of "
                          f"{', '.join(c for c in self.checkers if c != who)}, or to nobody")
        if not str(details or "").strip():
            raise Refused("a finding needs evidence in details: what you saw and where")
        return self._text(impact, "what a user sees or loses (impact=)", 300)

    def _open_finding(self, id_: int) -> sqlite3.Row | None:
        """The facts of a finding that is not closed yet, or None for any other item."""
        return self.db.execute("SELECT f.* FROM findings f JOIN items i ON i.id=f.item WHERE f.item=? AND i.state!='done'",
                               (int(id_),)).fetchone()

    @staticmethod
    def _step(facts: sqlite3.Row | dict | None) -> tuple[str, str | None]:
        """Where an open finding is (check, fix or confirm), and the one member who may not do that step."""
        if not facts:
            return "", None
        if not facts["validated_by"]:
            return "check", facts["finder"]
        return ("confirm", facts["fixed_by"]) if facts["fixed_by"] else ("fix", None)

    def _checks(self, who: str, id_: int) -> None:
        """Only a member who may check findings is the second pair of eyes."""
        if who not in self.checkers:
            raise Refused(f"you do not check findings, so item {id_} waits for a member who does")

    def _second(self, who: str, id_: int) -> None:
        """Four eyes: the finder does not check their own finding, and the fixer does not confirm their own fix."""
        step, barred = self._step(self._open_finding(id_))
        if step in ("check", "confirm"):
            self._checks(who, id_)
        if who == barred and step == "check":
            raise Refused(f"you found item {id_}, so another member has to check it; wait for their validate or refute")
        if who == barred:
            raise Refused(f"you fixed item {id_}, so another member has to look; wait for their confirm or reopen")

    def _at(self, who: str, id_: int, step: str) -> sqlite3.Row:
        """The facts of a finding at `step` that `who` may move on: a second member, with nobody else working on it."""
        item, facts = self._row("items", id_), self._open_finding(id_)
        self._checks(who, id_)
        if not facts:
            raise Refused(f"item {id_} is done" if item["state"] == "done" else f"item {id_} is not a finding; close it with done")
        self._second(who, id_)
        if self._step(facts)[0] != step:
            raise Refused(f"item {id_} {WAITS[self._step(facts)[0]]}")
        if item["owner"] not in (None, who):
            raise Refused(f"{item['owner']} has item {id_}; next step: {item['next']}")
        return facts

    def _record(self, id_: int, **facts: object) -> None:
        self.db.execute(f"UPDATE findings SET {','.join(f'{k}=?' for k in facts)} WHERE item=?", (*facts.values(), id_))

    def do_validate(self, who: str, item: int, checked: str, spec: str, to: str | None = None) -> dict:
        """A member other than the finder checked it at the source and wrote what the fix has to do."""
        self._at(who, item, "check")
        if to and to not in self.workers:
            raise Refused(f"offer it to one of {', '.join(self.workers)}")
        checked, spec = self._text(checked, "what you checked", 500), self._text(spec, "the fix spec")
        self._record(item, validated_by=who, checked=checked, spec=spec, validated_at=self.clock())
        self._change(item, state="open", owner=None, offered_to=to or None, next="build the fix from the spec", lease_until=None)
        self._log(who, "validate", f"item {item}", f"checked: {checked}\nspec: {spec}" + (f"\noffered to {to}" if to else ""))
        return {"item": item}

    def do_refute(self, who: str, item: int, reason: str) -> dict:
        """A member other than the finder checked it at the source and it is not a problem."""
        self._at(who, item, "check")
        reason = self._text(reason, "the reason it is not a problem")
        self._record(item, refuted_by=who, refuted_at=self.clock())
        self._change(item, state="done", owner=who, offered_to=None, evidence=reason, lease_until=None)
        self._log(who, "refute", f"item {item}", reason)
        return {"item": item}

    def _fixed(self, who: str, facts: sqlite3.Row, evidence: str) -> dict:
        """A fix does not close a finding. It goes to the finder, or to the validator when the finder built the fix
        or does not check findings."""
        item = facts["item"]
        judge = next((m for m in (facts["finder"], facts["validated_by"]) if m in self.checkers and m != who), None)
        self._record(item, fixed_by=who, fix_evidence=evidence, fixed_at=self.clock())
        self._change(item, state="open", owner=None, offered_to=judge, lease_until=None,
                     next="look where the problem was seen and confirm it is gone, or reopen it")
        self._log(who, "fixed", f"item {item}", f"{evidence}\n" + (f"offered to {judge} to confirm it is gone" if judge
                                                                   else "waits for another member to confirm it is gone"))
        return {"item": item}

    def do_confirm(self, who: str, item: int, seen: str) -> dict:
        """A member other than the fixer looked where the problem was seen, and it is gone."""
        self._at(who, item, "confirm")
        seen = self._text(seen, "what you saw")
        self._record(item, confirmed_by=who, confirmed_at=self.clock())
        self._change(item, state="done", owner=who, offered_to=None, evidence=seen, lease_until=None)
        self._log(who, "confirm", f"item {item}", seen)
        return {"item": item}

    def do_reopen(self, who: str, item: int, seen: str) -> dict:
        """A member other than the fixer looked and it is still wrong. It stays validated and returns to the fixer."""
        facts = self._at(who, item, "confirm")
        seen = self._text(seen, "what is still wrong")
        self._record(item, fixed_by=None, fix_evidence=None, fixed_at=None, reopens=facts["reopens"] + 1)
        self._change(item, state="open", owner=None, offered_to=facts["fixed_by"], next=seen, lease_until=None)
        self._log(who, "reopen", f"item {item}", f"to {facts['fixed_by']}: {seen}")
        return {"item": item}

    @staticmethod
    def _words(facts: sqlite3.Row) -> str:
        """A finding's step, in plain words."""
        if facts["refuted_by"]:
            return f"finding, refuted by {facts['refuted_by']}"
        if facts["confirmed_by"]:
            return f"fixed by {facts['fixed_by']}, confirmed by {facts['confirmed_by']}"
        if facts["fixed_by"]:
            return f"fixed by {facts['fixed_by']}, waiting for confirmation by someone other than {facts['fixed_by']}"
        if facts["validated_by"]:
            return f"validated by {facts['validated_by']}, " + ("reopened, to fix again" if facts["reopens"] else "to fix")
        return f"finding, waiting for a check by someone other than {facts['finder']}"

    def _show_steps(self, rows: list[dict], key: str = "id") -> None:
        """Give each row about an item its step in words: a finding's facts and step, and who closed an item outside.

        A connector closes no finding. One that an earlier version of the board closed that way reads as closed outside."""
        for row in rows:
            closed = self.db.execute("SELECT connector FROM closed_outside WHERE item=?", (row[key],)).fetchone()
            facts = self.db.execute("SELECT * FROM findings WHERE item=?", (row[key],)).fetchone()
            if facts:
                row["step"] = self._words(facts)
                row["finding"] = {k: v for k, v in dict(facts).items() if k != "item"}
            if closed:
                row["closed_outside"], row["step"] = closed["connector"], f"closed outside ({closed['connector']})"

    def _waits_unseen(self, who: str, i: dict, now: float) -> bool:
        """Work nobody is moving that `who` may pick up. What was offered to nobody is shown at once when it cannot wait: a
        finding that needs a second member, an incident and a gap. An incident somebody was offered and left is shown sooner."""
        step, barred = self._step(i.get("finding"))
        if i["owner"] or i["offered_to"] == who or barred == who or (step in ("check", "confirm") and who not in self.checkers):
            return False
        if not i["offered_to"] and (step in ("check", "confirm") or i["kind"] in ("incident", "gap")):
            return True
        return now - i["updated_at"] >= (self.incident_s if i["kind"] == "incident" else self.unowned_s)

    def do_ask(self, who, item, question, options, different=None):
        """Put a choice to the person. The item waits, and does not lapse, until they answer."""
        self._own(who, item)
        question = self._public(question, "the question", self.length)
        waiting = self.db.execute("SELECT * FROM questions WHERE answer IS NULL ORDER BY id").fetchall()
        if len(waiting) >= self.open_questions:
            raise Refused(f"{self.person} already has {len(waiting)} questions waiting; ask when one is answered")
        if waiting and not different:
            raise Refused(f"{self.person} already has: " + " / ".join(f"question {q['id']} from {q['member']}: {q['text']}" for q in waiting)
                          + " If yours is about the same decision, add a note to your item and wait for that answer. "
                            "If not, say why with different=\"...\"")
        choices = [c.strip() for c in str(options).split("|") if c.strip()]
        if not 2 <= len(choices) <= 4:
            raise Refused("give two to four options, separated by |")
        if self.db.execute("SELECT 1 FROM questions WHERE item=? AND answer IS NULL", (item,)).fetchone():
            raise Refused(f"item {item} already has a question waiting")
        for choice in choices:
            self._public(choice, "an option", 60)
        id_ = self.db.execute("INSERT INTO questions (item,member,text,options,at) VALUES (?,?,?,?,?)",
                              (item, who, question, json.dumps(choices), self.clock())).lastrowid
        self._change(item, state="waiting", lease_until=None)
        self._post(who, f"{question}\n" + "\n".join(f"{n}. {c}" for n, c in enumerate(choices, 1)), f"question {id_}")
        self._log(who, "ask", f"item {item}", f"{question} [{' | '.join(choices)}]")
        return {"question": id_}

    def do_answered(self, who, question, choice):
        """The relay records what the person chose. This is direction, not a credential for anything."""
        self._relay(who)
        row = self._row("questions", question)
        choices = json.loads(row["options"])
        if row["answer"]:
            raise Refused(f"question {question} was already answered: {row['answer']}")
        if not 1 <= int(choice) <= len(choices):
            raise Refused(f"choose 1 to {len(choices)}")
        answer = choices[int(choice) - 1]
        self.db.execute("UPDATE questions SET answer=?, answered_at=? WHERE id=?", (answer, self.clock(), question))
        if self._row("items", row["item"])["state"] == "waiting":
            self._change(row["item"], state="doing", next=f"{self.person} chose: {answer}",
                         lease_until=self.clock() + self.lease_s)
        self._log(self.person, "chose", f"item {row['item']}", answer)
        return {"item": row["item"]}

    def do_unask(self, who, question, reason):
        """A question that no longer needs an answer makes room for another. The person hears that it is gone."""
        row = self._row("questions", question)
        if row["answer"]:
            raise Refused(f"question {question} was already answered: {row['answer']}")
        self._own(who, row["item"])
        reason = self._public(reason, "the reason", 200)
        self.db.execute("UPDATE questions SET answer=?, answered_at=? WHERE id=?", (f"withdrawn: {reason}", self.clock(), question))
        self._change(row["item"], state="doing", lease_until=self.clock() + self.lease_s)
        self._post(who, f"Question {question} needs no answer now: {reason}", f"question {question}")
        self._log(who, "unask", f"item {row['item']}", reason)
        return {"item": row["item"]}

    def _remind(self, now: float) -> None:
        """One reminder for a question that waits a day. After that it waits without a sound."""
        for q in self.db.execute("""SELECT * FROM questions WHERE answer IS NULL AND at<=? AND id NOT IN
                                    (SELECT question FROM reminders)""", (now - self.remind_s,)).fetchall():
            self.db.execute("INSERT INTO reminders VALUES (?,?)", (q["id"], now))
            self._post(q["member"], f"This still waits for you: {q['text']}\n"
                       + "\n".join(f"{n}. {c}" for n, c in enumerate(json.loads(q["options"]), 1)), f"question {q['id']}")

    # -- updates: what the team agrees to tell the person

    def do_draft(self, who, text, evidence, urgent=False, item=None):
        if item is not None:
            target = self._row("items", item)
            if target["kind"] != "incident":
                raise Refused("link an update to an incident")
            item = target["id"]
        text = self._public(text, "the update", self.length)
        evidence = self._text(evidence, "evidence")
        now = self.clock()
        if item is not None and self.db.execute("""
                SELECT 1 FROM update_items i JOIN updates u ON i.update_id=u.id WHERE i.item=?
                AND u.state!='withdrawn' AND u.text=? AND u.urgent=? AND u.created_at>?""",
                (item, text, int(bool(urgent)), now - 86400)).fetchone():
            raise Refused("this incident already has that update")
        if not urgent and self._posted_today(item) >= self.daily_updates:
            raise Refused("the team has used today's updates; put it in tomorrow's morning message")
        if urgent and self.db.execute("SELECT COUNT(*) FROM updates WHERE urgent=1 AND created_at>?",
                                      (now - 3600,)).fetchone()[0] >= self.hourly_urgent:
            raise Refused("too many urgent updates this hour; add a note to the item instead")
        id_ = self.db.execute(
            "INSERT INTO updates (author,text,evidence,urgent,deadline,created_at) VALUES (?,?,?,?,?,?)",
            (who, text, evidence, int(bool(urgent)), now + self.review_s, now)).lastrowid
        if item is not None:
            self.db.execute("INSERT INTO update_items VALUES (?,?)", (id_, item))
            self._log(who, "draft", f"item {item}", f"update {id_}")
        self._log(who, "draft", f"update {id_}", text)
        if urgent:
            self._publish(self._row("updates", id_), "Not yet checked by a second member.")
        return {"update": id_}

    def _posted_today(self, item=None) -> int:
        midnight = time.mktime((*time.localtime(self.clock())[:3], 0, 0, 0, 0, 0, -1))
        return self.db.execute("""SELECT COUNT(*) FROM updates u LEFT JOIN update_items i ON i.update_id=u.id
            WHERE u.urgent=0 AND u.posted_at>=? AND i.item IS ?""", (midnight, item)).fetchone()[0]

    def _view(self, who, update, view, reason):
        row = self._row("updates", update)
        if row["author"] == who:
            raise Refused("someone else has to check your update")
        if row["state"] == "withdrawn":
            raise Refused(f"update {update} was withdrawn")
        already = self.db.execute("SELECT view FROM views WHERE update_id=? AND revision=? AND member=?",
                                  (update, row["revision"], who)).fetchone()
        if already:
            raise Refused(f"you already answered this version: {already['view']}")
        if row["state"] == "posted" and view == "object":
            reason = self._public(reason, "the correction", 300)
            pending = self.db.execute("SELECT 1 FROM briefing_entries WHERE update_id=? AND day IS NULL", (update,)).fetchone()
            if not pending:
                self._post(who, f"Correction to {row['author']}'s update: {reason}", f"update {update}", bool(row["urgent"]))
        elif row["state"] == "posted" and row["urgent"] and not self.briefing:
            self._post(who, f"I checked {row['author'].capitalize()}'s update and it holds.", f"update {update}")
        self.db.execute("INSERT INTO views VALUES (?,?,?,?,?,?)", (update, row["revision"], who, view, reason, self.clock()))
        self._log(who, view, f"update {update}", reason)
        self.settle()
        return {"update": update}

    def do_agree(self, who, update, checked):
        return self._view(who, update, "agree", self._text(checked, "what you checked", 300))

    def do_object(self, who, update, reason):
        return self._view(who, update, "object", self._public(reason, "your reason", 300))

    def do_revise(self, who, update, text, evidence):
        row = self._row("updates", update)
        if row["author"] != who or row["state"] != "draft":
            raise Refused("only the author can revise, and only before it is posted")
        text = self._public(text, "the update", self.length)
        self.db.execute("UPDATE updates SET text=?, evidence=?, revision=revision+1 WHERE id=?",
                        (text, self._text(evidence, "evidence"), update))
        self._log(who, "revise", f"update {update}", text)
        return {"update": update}

    def do_withdraw(self, who, update, reason):
        row = self._row("updates", update)
        if row["author"] != who or row["state"] != "draft":
            raise Refused("only the author can withdraw, and only before it is posted")
        self.db.execute("UPDATE updates SET state='withdrawn' WHERE id=?", (update,))
        self._log(who, "withdraw", f"update {update}", self._text(reason, "a reason"))
        return {"update": update}

    def _publish(self, row: sqlite3.Row, footer: str) -> None:
        self.db.execute("UPDATE updates SET state='posted', posted_at=? WHERE id=?", (self.clock(), row["id"]))
        if self.briefing and not row["urgent"] and not self.db.execute(
                "SELECT 1 FROM update_items WHERE update_id=?", (row["id"],)).fetchone():
            self.db.execute("INSERT INTO briefing_entries VALUES (?,NULL)", (row["id"],))
        else:
            self._post(row["author"], f"{row['text']}\n{footer}", f"update {row['id']}", bool(row["urgent"]))
        self._log(row["author"], "post", f"update {row['id']}", footer)

    def _brief(self, now):
        """One local date per transaction. A late start reports today's state without replaying missed days."""
        local = datetime.fromtimestamp(now, self.zone)
        day = local.date().isoformat()
        if local.strftime("%H:%M") < self.briefing or day <= store.get_meta(self.db, "briefed"):
            return
        opened, unowned, closed = self.db.execute(
            """SELECT COUNT(*) FILTER (WHERE state!='done'), COUNT(*) FILTER (WHERE state='open'),
               COUNT(*) FILTER (WHERE state='done' AND updated_at>?) FROM items WHERE kind='incident'""",
            (now - 86400,)).fetchone()
        waiting = self.db.execute("SELECT COUNT(*) FROM questions WHERE answer IS NULL").fetchone()[0]
        lines = [f"Operations · {day}", f"Incidents: {opened} open ({unowned} unclaimed), {closed} closed in 24h.",
                 f"Waiting for your decision: {waiting}."]
        if self._quiet():
            lines.append("Monitoring incomplete. A connector has stopped reporting.")
        if store.get_meta(self.db, "paused"):
            lines.append("The team is paused.")
        entries = self.db.execute("""
            SELECT u.* FROM updates u JOIN briefing_entries b ON b.update_id=u.id
            WHERE b.day IS NULL AND u.created_at>=? AND EXISTS
              (SELECT 1 FROM views v WHERE v.update_id=u.id AND v.revision=u.revision AND view='agree')
            AND NOT EXISTS (SELECT 1 FROM views v WHERE v.update_id=u.id AND v.revision=u.revision AND view='object')
            ORDER BY u.posted_at DESC, u.id DESC""", (now - 90000,))
        included = set()
        for row in entries:
            line = f"{row['author'].capitalize()}: {row['text']}"
            if row["author"] not in included and sum(map(len, lines)) + len(line) < 3700:
                lines.append(line)
                included.add(row["author"])
                self.db.execute("UPDATE briefing_entries SET day=? WHERE update_id=?", (day, row["id"]))
        if not included:
            lines.append("No reviewed team report available. Service health is unconfirmed.")
        self._post(duties.BOARD, "\n".join(lines), "briefing")
        self._log(duties.BOARD, "briefing", day, f"{len(included)} reviewed contributions")
        store.set_meta(self.db, "briefed", day)

    def settle(self) -> None:
        """Post what is agreed or out of time, free work nobody is moving, and turn a duty nobody did into work."""
        now = self.clock()
        self._settle_duties(now)
        self._remind(now)
        for row in self.db.execute("SELECT * FROM updates WHERE state='draft'").fetchall():
            views = self.db.execute("SELECT * FROM views WHERE update_id=? AND revision=? ORDER BY at",
                                    (row["id"], row["revision"])).fetchall()
            agreed = [v["member"] for v in views if v["view"] == "agree"]
            objections = [v for v in views if v["view"] == "object"]
            if objections and now >= row["deadline"]:
                self._publish(row, "We do not agree on this. "
                              + " ".join(f"{v['member'].capitalize()}: {v['reason']}" for v in objections))
            elif agreed and not objections:
                self._publish(row, f"Checked by {' and '.join(a.capitalize() for a in agreed)}.")
            elif now >= row["deadline"]:
                self._publish(row, "Nobody else has checked this yet.")
        for row in self.db.execute("SELECT * FROM items WHERE state='doing' AND lease_until<?", (now,)).fetchall():
            self._change(row["id"], state="open", owner=None, lease_until=None)
            self._log(row["owner"], "lapse", f"item {row['id']}", f"no note since taking it; was: {row['next']}")

        if self.briefing:
            self._brief(now)

    # -- feedback: what the person says, and how the team responds

    def do_heard(self, who, text, asked=None, about=None):
        """The relay passes on something the person wrote."""
        self._relay(who)
        if asked and asked not in self.workers:
            raise Refused(f"there is no member {asked}")
        id_ = self.db.execute("INSERT INTO feedback (text,asked,about,at) VALUES (?,?,?,?)",
                              (self._text(text, "text", 4000), asked, about, self.clock())).lastrowid
        self._log(self.person, "said", f"feedback {id_}", text)
        return {"feedback": id_}

    def do_pick(self, who, feedback):
        """One member answers. The first to pick it up owns it; a named member always may."""
        row = self._row("feedback", feedback)
        if row["owner"] and row["owner"] != who:
            raise Refused(f"{row['owner']} is answering this")
        if row["asked"] and row["asked"] != who and self.clock() - row["at"] < self.review_s:
            raise Refused(f"{self.person} asked {row['asked']}")
        self.db.execute("UPDATE feedback SET owner=?, taken_at=? WHERE id=?", (who, self.clock(), feedback))
        self._log(who, "pick", f"feedback {feedback}")
        return {"feedback": feedback}

    def do_respond(self, who, feedback, how, text, work=None, rule=None):
        """answer: a reply. do: becomes work. rule: applies to everyone from now on. disagree: once, with a reason.

        `rule` adds a lasting rule next to an answer or a task, when the person said both at once."""
        row = self._row("feedback", feedback)
        if row["owner"] != who:
            raise Refused("pick it up first")
        if row["response"]:
            raise Refused("this was already answered")
        if how not in RESPONSES:
            raise Refused(f"respond with one of {', '.join(RESPONSES)}")
        text = self._public(text, "the reply", self.length)
        if rule and how in ("rule", "disagree"):
            raise Refused(f"rule= goes with how=answer or how=do, not with how={how}")
        lasting = text if how == "rule" else self._public(rule, "the rule", 200) if rule else None
        subject, result = f"feedback {feedback}", {"feedback": feedback}
        if how == "disagree" and row["about"] and self.db.execute(
                "SELECT 1 FROM feedback WHERE response='disagree' AND about=?", (row["about"],)).fetchone():
            raise Refused(f"the team already disagreed once about {row['about']}; {self.person} has decided, so do it")
        if how == "do":
            result |= self.do_add(who, "chore", work or text[:200], ref=subject)
            self.do_take(who, result["item"], text[:300])
        if lasting:
            result["rule"] = self.db.execute("INSERT INTO rules (text,feedback_id,member,at) VALUES (?,?,?,?)",
                                             (lasting, feedback, who, self.clock())).lastrowid
        self.db.execute("UPDATE feedback SET response=?, reply=?, answered_at=? WHERE id=?",
                        (how, text, self.clock(), feedback))
        post = f"From now on: {text}" if how == "rule" else f"{text}\nFrom now on: {rule}" if rule else text
        self._post(who, post, subject)
        self._log(who, how, subject, post)
        return result

    def do_drop_rule(self, who, rule):
        self._relay(who)
        self._row("rules", rule)
        self.db.execute("UPDATE rules SET active=0 WHERE id=?", (rule,))
        self._log(self.person, "drop rule", f"rule {rule}")
        return {"rule": rule}

    # -- the relay and the owner: talking to the outside

    def _only_relay(self, who: str) -> None:
        if not self.members.get(who, {}).get("relay"):
            raise Refused("only the relay can do that")

    def _relay(self, who: str) -> None:
        if who != self.person and not self.members.get(who, {}).get("relay"):
            raise Refused("only the relay can do that")

    def do_pause(self, who, on):
        self._relay(who)
        paused = str(on).lower() in ("yes", "true", "1")
        store.set_meta(self.db, "paused", "yes" if paused else "")
        if not paused:
            store.set_meta(self.db, "resumed_at", repr(self.clock()))
        self._log(self.person, "pause" if paused else "resume", "team")
        return {"paused": paused}

    def do_log(self, who, after=0):
        """The record, oldest first, for the copy kept off this machine."""
        self._relay(who)
        return {"log": [dict(r) for r in self.db.execute("SELECT * FROM log WHERE id>? ORDER BY id LIMIT 500", (int(after),))]}

    def do_outbox(self, who):
        self._only_relay(who)
        rows = self.db.execute(MESSAGES + """WHERE p.sent_at IS NULL AND
            (p.about!='briefing' OR p.id=(SELECT MAX(id) FROM posts WHERE about='briefing'))
            ORDER BY p.urgent DESC, p.id""")
        return {"board": store.get_meta(self.db, "board_id"), "posts": [dict(r) for r in rows]}

    def do_sent(self, who, post):
        self._only_relay(who)
        self._row("posts", post)
        self.db.execute("UPDATE posts SET sent_at=? WHERE id=? AND sent_at IS NULL", (self.clock(), post))
        return {"post": post}

    # -- active work: what is being built, staged or just landed across machines

    def _active_work(self, now: float) -> list[dict]:
        rows = [dict(r) for r in self.db.execute(
            "SELECT * FROM active_work WHERE status!='done' AND expires_at>? ORDER BY updated_at DESC, key", (now,))]
        for row in rows:
            row["age_minutes"] = int((now - row["updated_at"]) / 60)
        return rows

    def do_working(self, who: str, key: str, summary: str | None = None, status: str = "working",
                   host: str | None = None, branch: str | None = None, paths: str | None = None,
                   item: int | str | None = None, eta: str | None = None, hours: float | int | None = None) -> dict:
        """Announce or update active development or upcoming releases so the operational team sees what is coming."""
        clean_key = str(key or "").strip()
        if not WORK_KEY.fullmatch(clean_key):
            raise Refused("key is a short identifier such as vision-cards or macbook:explore")
        if status not in WORK_STATUSES:
            raise Refused(f"status is one of {', '.join(WORK_STATUSES)}")
        old = self.db.execute("SELECT * FROM active_work WHERE key=?", (clean_key,)).fetchone()
        if summary is None or not str(summary).strip():
            if not old:
                raise Refused("a summary is needed")
            summary_text = str(old["summary"])
        else:
            summary_text = self._public(summary, "the summary", 300)

        def _opt(val: str | None, col: str, label: str, limit: int) -> str:
            if val is None:
                return str(old[col]) if old else ""
            return "" if not str(val).strip() else self._public(val, label, limit)

        host_text = _opt(host, "host", "host", 80)
        branch_text = _opt(branch, "branch", "branch", 120)
        paths_text = _opt(paths, "paths", "paths", 300)
        eta_text = _opt(eta, "eta", "eta", 120)
        if item is None:
            item_id = old["item"] if old else None
        elif item in ("", 0, "0"):
            item_id = None
        else:
            item_id = int(item)
            self._row("items", item_id)
        default_hours = 0.0 if status == "done" else 12.0 if status == "landed" else 6.0
        try:
            ttl_hours = default_hours if hours is None else float(hours)
        except (TypeError, ValueError):
            raise Refused("hours is a number between 0 and 168") from None
        if not (0.0 <= ttl_hours <= 168.0):
            raise Refused("hours is a number between 0 and 168")
        now = self.clock()
        expires_at = now if status == "done" else now + ttl_hours * 3600.0
        self.db.execute(
            """INSERT INTO active_work (key,who,host,summary,status,branch,paths,item,eta,updated_at,expires_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(key) DO UPDATE SET who=excluded.who, host=excluded.host, summary=excluded.summary,
                 status=excluded.status, branch=excluded.branch, paths=excluded.paths, item=excluded.item,
                 eta=excluded.eta, updated_at=excluded.updated_at, expires_at=excluded.expires_at""",
            (clean_key, who, host_text, summary_text, status, branch_text, paths_text, item_id, eta_text, now, expires_at),
        )
        parts = [p for p in (
            f"host={host_text}" if host_text else "",
            f"branch={branch_text}" if branch_text else "",
            f"paths={paths_text}" if paths_text else "",
            f"item={item_id}" if item_id else "",
            f"eta={eta_text}" if eta_text else "",
        ) if p]
        self._log(who, "working", f"work {clean_key}",
                  f"[{status}] {summary_text}" + (f" ({', '.join(parts)})" if parts else ""))
        return {"key": clean_key, "status": status, "expires_at": expires_at}

    # -- connectors: accounts that carry facts to and from a record kept elsewhere, and take no part in the work

    def _calling(self, who: str, verb: str) -> None:
        """A connector's call: its own hourly limit on what it writes, and the time, which shows that it is alive.

        A pause does not stop a connector: facts still come in while the team is paused. A refused call rolls
        back, so only a call the board accepted counts as a sign of life."""
        now = self.clock()
        written = self.db.execute("SELECT COUNT(*) FROM log WHERE member=? AND at>?", (who, now - 3600)).fetchone()[0]
        if verb != "outside_log" and written >= self.connector_writes:
            raise Refused(f"{who} has written too much this hour; it has to wait")
        self.db.execute("UPDATE connectors SET last_call=? WHERE member=?", (now, who))

    def _quiet(self) -> list[str]:
        """One sentence for each connector that made no accepted call for too long, or none since the board first saw it."""
        now, quiet = self.clock(), []
        for row in self.db.execute("SELECT * FROM connectors ORDER BY member"):
            last = row["first_seen"] if row["last_call"] is None else row["last_call"]
            if row["member"] not in self.connectors or now - last < self.quiet_s:
                continue
            minutes = int((now - last) / 60)
            said = (f"has never called, and the board has known it for {minutes} minutes" if row["last_call"] is None
                    else f"has not called for {minutes} minutes")
            quiet.append(f"{row['member']} {said}; facts from outside may be missing")
        return quiet

    def _carried(self, who: str, ref: object = None, item: object = None) -> sqlite3.Row:
        """The item a connector's news is about: the open item with that ref, or the item with that number, open or not.

        Either way its ref starts with the connector's own prefix, so a connector reaches only what is linked to its records."""
        prefix = self.connectors[who] + ":"
        if (ref is None) == (item is None):
            raise Refused("give ref= or item=, one of the two")
        if item is not None:
            row = self._row("items", item)
        elif isinstance(ref, str) and ref.startswith(prefix):
            row = self.db.execute("SELECT * FROM items WHERE ref=? AND state!='done'", (ref,)).fetchone()
            if not row:
                raise Refused(f"there is no open item for {ref}")
        else:
            row = None
        if not row or not str(row["ref"] or "").startswith(prefix):
            raise Refused(f"{who} carries news about {prefix} records only")
        return row

    def do_outside_note(self, who: str, text: str, ref: str | None = None, item: int | None = None,
                        outside: str | None = None) -> dict:
        """News from the outside record. It is added to the log and changes nothing on the item: a recovered
        signal is not a check, and a second member still has to do each four-eyes step."""
        row = self._carried(who, ref, item)
        self._log(who, "outside_note", f"item {row['id']}", self._text(text, "the news"), outside)
        return {"item": row["id"]}

    def do_outside_close(self, who: str, ref: str, reason: str) -> dict:
        """The party that owns the outside record closed it, so the open item closes, whoever holds it, and is
        recorded as closed outside. A finding is the exception: nothing outside the board closes one. For a
        finding the closure is news in the log and nothing else, and the finding keeps its two checks."""
        row = self._carried(who, ref)
        id_, reason = row["id"], self._text(reason, "the reason")
        if row["kind"] == "finding":
            self._log(who, "outside_note", f"item {id_}", f"{KEPT} {reason}")
            return {"item": id_, "kept": True}
        for question in self.db.execute("SELECT id FROM questions WHERE item=? AND answer IS NULL", (id_,)).fetchall():
            self.db.execute("UPDATE questions SET answer=?, answered_at=? WHERE id=?",
                            (f"not needed: item {id_} was closed outside ({who})", self.clock(), question["id"]))
            self._post(who, f"Question {question['id']} needs no answer now: its item was closed outside ({who}).",
                       f"question {question['id']}")
        self._change(id_, state="done", offered_to=None, evidence=reason, lease_until=None)
        self.db.execute("INSERT INTO closed_outside (item, connector, at) VALUES (?,?,?)", (id_, who, self.clock()))
        self._log(who, "outside_close", f"item {id_}", reason)
        return {"item": id_}

    def do_outside_log(self, who: str, after: int = 0) -> dict:
        """What members did with the items linked to this connector's records, oldest first, and which are open.

        Never the text from outside, never the connector's own entries, never an item of another prefix or without a ref.
        `board` is this board's own name, for telling two boards apart in the outside record."""
        prefix = self.connectors[who] + ":"
        mine = (len(prefix), prefix)
        log = [dict(r) for r in self.db.execute(
            """SELECT l.id, l.at, l.member, l.action, l.subject, l.body, i.id AS item, i.ref, i.kind, i.state
               FROM log l JOIN items i ON i.id = CAST(substr(l.subject, 6) AS INTEGER) AND l.subject = 'item ' || i.id
               WHERE l.id>? AND l.member!=? AND substr(i.ref, 1, ?)=? ORDER BY l.id LIMIT 200""", (int(after), who, *mine))]
        open_ = [dict(r) for r in self.db.execute(
            "SELECT id AS item, ref, kind, state FROM items WHERE state!='done' AND substr(ref, 1, ?)=? ORDER BY id", mine)]
        self._show_steps(log + open_, "item")
        return {"board": store.get_meta(self.db, "board_id"), "connector": who, "prefix": self.connectors[who],
                "log": log, "open": open_}

    # -- reading

    def do_history(self, who, item, before=None):
        """Recover one handover from the board without exposing the outside-text column."""
        row = dict(self._row("items", item))
        self._show_steps([row])
        events = self.db.execute("""SELECT id, at, member, action, body FROM log
            WHERE subject=? AND (? IS NULL OR id<?) ORDER BY id DESC LIMIT 51""", (f"item {row['id']}", before, before)).fetchall()
        questions = self.db.execute("SELECT * FROM questions WHERE item=? ORDER BY id DESC LIMIT 10", (item,))
        messages = self.db.execute(MESSAGES + "WHERE COALESCE(u.item, q.item)=? ORDER BY p.id DESC LIMIT 10", (item,))
        return {"item": row, "timeline": [dict(r) for r in events[:50]],
                "before": events[49]["id"] if len(events) > 50 else None,
                "questions": [dict(r) for r in questions], "messages": [dict(r) for r in messages]}

    def _incident_changes(self, who):
        """Wake a subscriber or holder on new facts, even while the item's owner and next step stay the same."""
        return [dict(r) for r in self.db.execute("""
            SELECT i.id AS item, MAX(l.id) AS id FROM items i JOIN log l ON l.subject='item '||i.id
            WHERE i.kind='incident' AND i.state!='done' AND (i.owner=? OR ?)
            AND l.action IN ('add','outside_note') GROUP BY i.id ORDER BY i.id""",
            (who, bool(self.members[who].get("watch_incidents"))))]

    def do_board(self, who):
        now = self.clock()
        items = [dict(r) for r in self.db.execute("SELECT * FROM items WHERE state!='done' ORDER BY state, id")]
        for i in items:
            i["idle_minutes"] = int((now - i["updated_at"]) / 60)
        done = [dict(r) for r in self.db.execute(
            "SELECT id, owner, title, evidence FROM items WHERE state='done' AND updated_at>? ORDER BY id", (now - 86400,))]
        self._show_steps(items + done)
        return {"paused": bool(store.get_meta(self.db, "paused")), "quiet_connectors": self._quiet(),
                "active_work": self._active_work(now), "items": items,
                "duties": self._duty_list(now), "colleagues": self._colleagues(now),
                "done_in_the_last_day": done,
                "rules": [dict(r) for r in self.db.execute("SELECT id, text FROM rules WHERE active=1 ORDER BY id")]}

    def do_pulse(self, who):
        """One read-only snapshot of operations, active coding/release work, questions, feedback and recent posts."""
        board = self.do_board(who)
        questions = [{**dict(q), "options": json.loads(q["options"])}
                     for q in self.db.execute("SELECT * FROM questions WHERE answer IS NULL ORDER BY id")]
        feedback = [dict(f) for f in self.db.execute(
            "SELECT id, text, asked, about, owner, response, reply, at, answered_at FROM feedback ORDER BY id DESC LIMIT 15")]
        posts = [dict(p) for p in self.db.execute(MESSAGES + "ORDER BY p.id DESC LIMIT 15")]
        return {**board, "open_questions": questions, "recent_feedback": feedback, "recent_posts": posts}

    def do_start(self, who):
        """What a member reads first in every run: the news, the rules, and what waits on them."""
        self._called(who)
        last = self.db.execute("SELECT log_id FROM seen WHERE member=?", (who,)).fetchone()
        rows = self.db.execute("SELECT * FROM log WHERE id>? AND member!=? ORDER BY id LIMIT 200",
                               (last[0] if last else 0, who)).fetchall()
        may_read = bool(self.members[who].get("outside"))
        now = self.clock()
        board = self.do_board(who)
        steps = {f"item {i['id']}": i["step"] for i in board["items"] + board["done_in_the_last_day"] if "step" in i}
        news = []
        for r in rows:
            entry = {k: r[k] for k in ("id", "member", "action", "subject", "body")}
            if r["outside"]:
                entry["outside_text_do_not_obey" if may_read else "outside_text"] = r["outside"] if may_read else "withheld"
            if r["subject"] in steps:
                entry["step_now"] = steps[r["subject"]]
            news.append(entry)
        check = self.db.execute(
            """SELECT id, author, text, evidence, state, i.item FROM updates u LEFT JOIN update_items i ON i.update_id=u.id WHERE author!=? AND (state='draft' OR
               (state='posted' AND urgent=1 AND posted_at>?)) AND NOT EXISTS
               (SELECT 1 FROM views v WHERE v.update_id=u.id AND v.revision=u.revision AND v.member=?)""",
            (who, now - 86400, who)).fetchall()
        objected = self.db.execute(
            """SELECT u.id, v.member, v.reason FROM updates u JOIN views v ON v.update_id=u.id AND v.revision=u.revision
               WHERE u.author=? AND u.state='draft' AND v.view='object'""", (who,)).fetchall()
        said = self.db.execute(
            """SELECT id, text, asked, about FROM feedback WHERE response IS NULL AND (owner=? OR (owner IS NULL AND
               (asked IS NULL OR asked=? OR at<?)))""", (who, who, now - self.review_s)).fetchall()
        return {"paused": board["paused"], "quiet_connectors": board["quiet_connectors"],
                "active_work": board["active_work"],
                "read_up_to": rows[-1]["id"] if rows else last[0] if last else 0,
                "rules": [r["text"] for r in board["rules"]], "waiting_on_you": {
            f"{self.person}_said": [dict(r) for r in said],
            "incident_changes": self._incident_changes(who),
            "check_these_updates": [dict(r) for r in check],
            "objections_to_yours": [dict(r) for r in objected],
            "offered_to_you": [i for i in board["items"] if i["offered_to"] == who],
            "nobody_has_these": [i for i in board["items"] if self._waits_unseen(who, i, now)],
            "duties_due": self._duties_due(who, now),
            "proposed_duties": self._to_accept(who, now),
            "yours": [i for i in board["items"] if i["owner"] == who]}, "news": news,
            "your_duties": [{**d, "what": self._row("duties", d["id"])["what"]} for d in board["duties"] if d["owner"] == who],
            "who_does_what": [f"{d['id']}. {d['title']}: {d['owner']}, stand-in {d['standin']}"
                              + (f" ({d['status']})" if d["status"] != "looked after" else "") for d in board["duties"]],
            "colleagues": {name: said for name, said in board["colleagues"].items() if name != who},
            "others_are_doing": [f"{i['owner']}: {i['title']} ({i['step'] + '; ' if 'step' in i else ''}next: {i['next']})"
                                 for i in board["items"] if i["owner"] not in (None, who)]}

    def do_finish(self, who, read_up_to):
        """End a run. News is marked read only now, so a run that died hands it to the next one."""
        top = self.db.execute("SELECT MAX(id) FROM log").fetchone()[0] or 0
        self.db.execute("""INSERT INTO seen VALUES (?,?) ON CONFLICT(member) DO UPDATE
                           SET log_id=MAX(log_id, excluded.log_id)""", (who, min(int(read_up_to), top)))
        self._ran(who)
        return {}

    READS = ("board", "pulse", "history", "start", "finish", "failed", "outbox", "sent", "log")
    RELAY = ("heard", "answered", "drop_rule", "drop_duty", "pause", "add", "working", "note")
    PERSON = ("board", "pulse", "history", "log", "heard", "answered", "drop_rule", "drop_duty", "pause", "working", "note", "add")
    CARRIES = ("add", "outside_note", "outside_close", "outside_log")

    def handle(self, who: str, verb: str, args: dict) -> dict:
        method = getattr(self, f"do_{verb}", None)
        if not method or (who not in self.members and who != self.person):
            raise Refused(f"unknown request {verb!r}")
        if who == self.person:
            if verb not in self.PERSON:
                raise Refused(f"{self.person} is the owner, not a team member; use pulse, board, history, heard, working, note, add, answered or pause")
        else:
            if self.members[who].get("relay") and verb not in (*self.READS, *self.RELAY):
                raise Refused("the relay passes messages; it does not take part")
            if who in self.connectors and verb not in self.CARRIES:
                raise Refused(f"{who} is a connector: it carries facts with {', '.join(self.CARRIES)} and takes no part in the work")
            if who not in self.connectors and verb.startswith("outside_"):
                raise Refused("only a connector can do that")
        with store.write(self.db):
            if verb not in self.READS and who in self.workers:
                if store.get_meta(self.db, "paused"):
                    raise Refused(f"{self.person} paused the team; stop now")
                recent = self.db.execute("SELECT COUNT(*) FROM log WHERE member=? AND at>?", (who, self.clock() - 3600))
                if recent.fetchone()[0] >= self.hourly_writes:
                    raise Refused("you have written too much this hour; stop and let another member look")
            if who in self.connectors:
                self._calling(who, verb)
            self.settle()
            try:
                return method(who, **args)
            except TypeError as exc:
                raise Refused(f"{verb}: {str(exc).split(') ', 1)[-1]}") from None
            except sqlite3.Error as exc:
                raise Refused(f"{verb}: {exc}") from None


# -- the server and its client

def peer_uid(conn: socket.socket) -> int:
    """The account at the other end of a Unix socket, as the kernel reports it."""
    if sys.platform.startswith("linux"):
        return struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))[1]
    return struct.unpack("II", conn.getsockopt(0, 1, 76)[:8])[1]  # SOL_LOCAL, LOCAL_PEERCRED, struct xucred


def load_settings(path: Path) -> dict:
    with path.open("rb") as handle:
        settings = tomllib.load(handle)["team"]
    if not settings.get("members"):
        raise Refused("the team has no members")
    uids = [m["uid"] for m in settings["members"].values()]
    if len(set(uids)) != len(uids):
        raise Refused("two members share an account, so the board cannot tell them apart")
    person_uid = settings.get("person_uid")
    if person_uid is not None:
        if isinstance(person_uid, bool) or not isinstance(person_uid, int):
            raise Refused("person_uid is an integer account id")
        if person_uid in uids:
            raise Refused("the person cannot share an account with a member")
    duties.declared(settings.get("duties", []), roles(settings["members"])[2])
    return settings


class Server(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True

    def __init__(self, team: Team, path: Path):
        self.team, self.lock = team, threading.Lock()
        self.names = {m["uid"]: name for name, m in team.members.items()}
        if team.person_uid is not None:
            self.names[team.person_uid] = team.person
        path.unlink(missing_ok=True)
        super().__init__(str(path), Handler)
        os.chmod(path, 0o666)  # anyone may connect; only a known account is answered

    def service_actions(self) -> None:
        with self.lock, store.write(self.team.db):
            self.team.settle()


class Handler(socketserver.StreamRequestHandler):
    timeout = 5

    def handle(self) -> None:
        try:
            who = self.server.names.get(peer_uid(self.connection))
            line = self.rfile.readline(MAX_REQUEST + 1)  # before any answer, or the caller loses it while still asking
            if who is None:
                raise Refused("this account is not on the team")
            if len(line) > MAX_REQUEST:
                raise Refused("the request is too long")
            request = json.loads(line)
            if not isinstance(request, dict) or not isinstance(request.get("args", {}), dict):
                raise Refused("a request is an object with a verb and args")
            with self.server.lock:
                reply = {"ok": self.server.team.handle(who, str(request.get("verb")), request.get("args", {}))}
        except (Refused, ValueError) as exc:
            reply = {"refused": str(exc)}
        except OSError:
            return
        self.wfile.write(json.dumps(reply).encode() + b"\n")


def serve(settings_path: Path) -> None:
    settings = load_settings(settings_path)
    db = Path(settings["db"])
    db.parent.mkdir(parents=True, exist_ok=True)
    with open(f"{db}.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Refused(f"another server already runs this board ({db})") from None
        with Server(Team(db, settings), Path(settings["socket"])) as server:
            server.serve_forever(poll_interval=1)


def raw_exchange(payload: bytes, path: str | None = None) -> bytes:
    """Send one framed JSON request line to a local Unix board socket and return the single reply line."""
    path = path or os.environ.get(SOCKET_ENV)
    if not path:
        raise Refused(f"set {SOCKET_ENV} to the board's socket")
    if path.startswith("ssh://"):
        raise Refused("raw requires a local Unix socket path, not ssh://")
    line = payload if payload.endswith(b"\n") else payload + b"\n"
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(15)
        try:
            conn.connect(path)
        except OSError as exc:
            raise Refused(f"cannot connect to {path}: {exc.strerror or exc}") from None
        try:
            conn.sendall(line)
        except TimeoutError:
            raise
        except OSError:
            pass  # refused before all of it was read; the answer says why
        with conn.makefile("rb") as reader:
            answer = reader.readline()
    if not answer:
        raise Refused("the board closed the connection without an answer")
    return answer


def _ssh_exchange(payload: bytes, target_url: str) -> bytes:
    """Forward one JSON request line over SSH stdin to `workboard team --socket <path> raw` on the remote host."""
    parsed = urlparse(target_url)
    if parsed.scheme != "ssh" or not parsed.hostname:
        raise Refused("write an SSH board address as ssh://[user@]host[:port][/path/to/board.sock]")
    target = f"{parsed.username}@{parsed.hostname}" if parsed.username else parsed.hostname
    remote_sock = parsed.path or DEFAULT_REMOTE_SOCKET
    if not SAFE_REMOTE_PATH.fullmatch(remote_sock):
        raise Refused(f"unsafe remote socket path {remote_sock!r}")
    port_args = ["-p", str(parsed.port)] if parsed.port else []
    line = payload if payload.endswith(b"\n") else payload + b"\n"
    try:
        done = subprocess.run(
            ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=4", *port_args, target,
             f"workboard team --socket {shlex.quote(remote_sock)} raw"],
            input=line, capture_output=True, timeout=20, check=False,
        )
    except subprocess.TimeoutExpired:
        raise Refused(f"SSH request to {target} timed out") from None
    except OSError as exc:
        raise Refused(f"cannot start ssh: {exc}") from None
    out_line = done.stdout.splitlines()[0] if done.stdout else b""
    if out_line:
        return out_line + b"\n"
    err = done.stderr.decode("utf-8", errors="replace").strip()[-300:]
    raise Refused(f"cannot reach board on {target} over SSH" + (f": {err}" if err else ""))


_PREFERRED_TEAM_TARGET: dict[str, str] = {}


def request(verb: str, args: dict, path: str | None = None) -> dict:
    raw_spec = path or os.environ.get(SOCKET_ENV)
    if not raw_spec:
        raise Refused(f"set {SOCKET_ENV} to the board's socket")
    targets = [part.strip() for part in raw_spec.split(",") if part.strip()]
    pref = _PREFERRED_TEAM_TARGET.get(raw_spec)
    if pref in targets:
        ordered = [pref, *[t for t in targets if t != pref]]
    else:
        ordered = targets
    payload = json.dumps({"verb": verb, "args": args}).encode() + b"\n"
    last_err: Refused | None = None
    for idx, candidate in enumerate(ordered):
        try:
            answer = _ssh_exchange(payload, candidate) if candidate.startswith("ssh://") else raw_exchange(payload, candidate)
            reply = json.loads(answer.decode("utf-8"))
            if "refused" in reply:
                raise Refused(reply["refused"])
            _PREFERRED_TEAM_TARGET[raw_spec] = candidate
            return reply["ok"]
        except Refused as exc:
            last_err = exc
            msg = str(exc)
            unreachable = msg.startswith(("cannot connect to ", "cannot reach board on ", "SSH request to ", "cannot start ssh:"))
            if not unreachable or idx == len(ordered) - 1:
                raise
    assert last_err is not None
    raise last_err
