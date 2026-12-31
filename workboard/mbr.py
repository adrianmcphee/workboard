"""The Move Big Rocks connector for the team board.

This module owns one optional process that carries facts both ways between a
team board and a Move Big Rocks workspace. It runs under its own account, which
is the board's connector member and the only holder of the Move Big Rocks
credential.

In: a new or changed incident, issue or case becomes a board item, or news on
the item that is open for it. Out: what members did with such an item becomes an
internal note on the linked case, and a closed item proposes to resolve the
case. The two sides are not equal. Move Big Rocks owns the record, the text of
customers and applications, whether a signal fires, and the resolve, which a
person approves there. The board owns who works on it, the next step, the
four-eyes checks and the evidence.

The decisions are plain functions over plain values. The two edges are the
`mbr` command-line tool, run as a child with an argument list and the
credential in its environment only, and the board's socket.
"""
from __future__ import annotations

import dataclasses
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import tomllib
import traceback
from contextlib import contextmanager, suppress
from typing import Callable, Iterator

from . import team

CODES = ("auth", "unreachable", "unsupported", "contract", "board", "other")  # why a round failed: all the board ever hears
ACTIONS = ("add", "take", "note", "hand", "ask", "done", "validate", "refute", "fixed", "confirm", "reopen")
WRITE_BACK = ("take", "validate", "refute", "fixed", "confirm", "reopen", "done")  # steps written on the case by default
CLOSES = ("done", "confirm", "refute")  # steps that close an item, after which resolving the case is proposed
CAPABILITIES = {"case.note": {"case_id", "body"}, "case.resolve": {"case_id", "override_reason"}}  # all that is ever proposed
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
URL = re.compile(r"https://[^\s/]+(/\S*)?|http://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?(/\S*)?")
LIMIT = 8192          # bytes of a note or a reason: the bound Move Big Rocks itself sets
MAX_OUTSIDE = 4000    # characters of a stranger's text kept with an item
MAX_OUTPUT = 16 * 1024 * 1024
MAX_PAGES = 50        # pages of 100 in one list; more is a list the connector does not act on
MAX_SHOWS = 40        # single records read in one round, the alerts of an incident among them
MAX_ALERTS = 12       # alert names kept of one incident
MAX_TITLE = 200       # characters of an item's title: the bound the board itself sets
MAX_TOKEN = 8192
MASK = "[masked]"
CUT = "\n[cut by Workboard: the rest is on the team board]"
STILL_FIRING = "\nThe signal was still firing when this was proposed."
GONE = "Move Big Rocks no longer shows this record. The item stays open until a member closes it."
UNNAMED = "Its alert names could not be read; they follow as news when they can."
NAMED_LATER = "Move Big Rocks: the alert names of this incident, read now. "
STAYS = " The signal still fires, so the item stays open."
ASKED = "Move Big Rocks was asked to resolve the case. A person approves that there."
BACK = "Move Big Rocks answers again. Close this item when nothing was missed."
DOWN = {"auth": "Move Big Rocks refuses the connector's credential or its permissions. Until that is put right, nothing "
                "comes in from there and nothing is written there.",
        "unreachable": "Move Big Rocks cannot be reached. Until it can, nothing comes in from there.",
        "unsupported": "Move Big Rocks does not offer something the connector reads; an extension may be off.",
        "contract": "Move Big Rocks answers in a form the connector does not know; the two may be of different versions.",
        "board": "The board refuses what the connector sends; its settings may name a member the board does not know.",
        "other": "The connector's rounds fail for a reason it has no name for; its own output says more."}
REMOTE = ("unauthenticated", "forbidden", "not_found", "conflict", "invalid_request", "precondition_failed",
          "deadline_exceeded", "request_canceled", "rate_limited", "client_error", "http_error", "internal_error")
DEFINITE = {"unauthenticated": "auth", "forbidden": "auth", "not_found": "other", "conflict": "other",
            "invalid_request": "contract", "precondition_failed": "other"}  # refusals after which nothing was written
# What ends the writing of one log entry for good: Move Big Rocks refused this very write, or carried it out and failed.
FOR_GOOD = ("not_found", "invalid_request", "precondition_failed", "failed", "canceled")
KIND = {"incident": "incident", "issue": "incident", "case": "support"}  # the kind of board item a record becomes
SECTION = {"incident": "incidents", "issue": "issues", "case": "cases"}
LISTED = {"incidents": "environments", "issues": "levels", "cases": "statuses"}
RANK = {"critical": 0, "fatal": 0, "urgent": 0, "high": 1, "error": 1, "major": 1, "warning": 2, "medium": 2, "normal": 2,
        "minor": 3, "low": 3, "info": 4, "debug": 5}
DID = {"add": "added it", "take": "took it", "note": "added a note", "hand": "handed it over", "ask": "asked the person",
       "done": "closed it", "validate": "validated the finding", "refute": "refuted the finding", "fixed": "reported a fix",
       "confirm": "confirmed that it is gone", "reopen": "reopened it"}
# The only commands ever run: how many identifiers each takes, and which flags besides --workspace and --json.
SHAPES: dict[tuple[str, str], tuple[int, set[str]]] = {
    ("incidents", "list"): (0, {"--environment", "--limit", "--after"}),
    ("incidents", "show"): (1, set()),
    ("issues", "list"): (0, {"--status", "--level", "--limit", "--offset"}),
    ("issues", "show"): (1, set()),
    ("cases", "list"): (0, {"--status", "--limit", "--after"}),
    ("cases", "show"): (1, {"--thread-limit", "--attachment-limit"}),
    ("operations", "wait"): (1, {"--timeout"}),
    ("operations", "prepare"): (0, {"--input-file"}),
    ("operations", "propose"): (0, {"--input-file"}),
}
FRESH = {"version": 1, "board": "", "prefix": "", "cursor": 0, "seen": {}, "baselined": False, "writing": {},
         "failed_rounds": 0, "down": "", "open": [], "turn": 0}


class Unusable(ValueError):
    """The settings, the credential file or the state cannot be used. The connector does not start."""


class Failure(Exception):
    """A step of a round failed. `code` is one of CODES. `remote` is the other side's own word for it, from a
    known list. `uncertain` says that a write may have happened all the same. `said` is a refusal of the board,
    in the board's words. `part` says which write of a log entry it was. The words of Move Big Rocks are never kept."""

    def __init__(self, code: str, remote: str = "", uncertain: bool = True, said: str = ""):
        super().__init__(code)
        self.code, self.remote, self.uncertain, self.said, self.part = code, remote, uncertain, said, ""


# -- settings and the credential

@dataclasses.dataclass(frozen=True)
class Settings:
    command: str
    url: str
    workspace: str
    token_file: Path
    state: Path
    socket: str
    poll_seconds: float = 60
    max_new: int = 5
    write_back: tuple[str, ...] = WRITE_BACK
    propose_resolve: bool = True
    timeout_seconds: float = 30
    incidents: dict | None = None
    issues: dict | None = None
    cases: dict | None = None


def _number(value: object, low: float, high: float, whole: bool = False) -> bool:
    kinds = (int,) if whole else (int, float)
    return isinstance(value, kinds) and not isinstance(value, bool) and low <= value <= high


def _section(name: str, table: object) -> dict | None:
    """One of [mbr.incidents], [mbr.issues] and [mbr.cases]: what to read, and whom to offer it to."""
    if table is None:
        return None
    listed = LISTED[name]
    if not isinstance(table, dict):
        raise Unusable(f"[mbr.{name}] is a table")
    for key in table:
        if key not in (listed, "to"):
            raise Unusable(f"[mbr.{name}] has no setting {key}")
    words = table.get(listed)
    if not isinstance(words, list) or not words or not all(isinstance(w, str) and WORD.fullmatch(w) for w in words):
        raise Unusable(f"[mbr.{name}] {listed} is a list of plain words, with at least one in it")
    if "to" in table and not (isinstance(table["to"], str) and WORD.fullmatch(table["to"])):
        raise Unusable(f"[mbr.{name}] to is the name of one member")
    return dict(table)


def _checked(table: dict) -> dict:
    """The [mbr] table with every value checked, as the fields of Settings."""
    for key in table:
        if key not in {f.name for f in dataclasses.fields(Settings)}:
            raise Unusable(f"[mbr] has no setting {key}")
    command, url = table.get("command", "mbr"), table.get("url")
    if not isinstance(command, str) or not shutil.which(command):
        raise Unusable(f"the mbr command {command} was not found, or this account may not run it")
    if not isinstance(url, str) or not URL.fullmatch(url):
        raise Unusable("url is the https address of Move Big Rocks")
    if not isinstance(table.get("workspace"), str) or not UUID.fullmatch(table["workspace"]):
        raise Unusable("workspace is the identifier of the workspace, a UUID in lower case")
    for key in ("token_file", "state", "socket"):
        if not isinstance(table.get(key), str) or not os.path.isabs(table[key]):
            raise Unusable(f"{key} is an absolute path")
    for key, low, high, whole in (("poll_seconds", 1, 86400, False), ("max_new", 1, 50, True), ("timeout_seconds", 1, 300, False)):
        if key in table and not _number(table[key], low, high, whole):
            raise Unusable(f"{key} is a {'whole ' if whole else ''}number from {low} to {high}")
    steps = table.get("write_back", list(WRITE_BACK))
    if not isinstance(steps, list) or not all(isinstance(step, str) for step in steps):
        raise Unusable("write_back is a list of steps")
    for step in steps:
        if step not in ACTIONS:
            raise Unusable(f"write_back names steps of the board ({', '.join(ACTIONS)}), and {step} is not one")
    if not isinstance(table.get("propose_resolve", True), bool):
        raise Unusable("propose_resolve is true or false")
    sections = {name: _section(name, table.get(name)) for name in LISTED}
    if not any(sections.values()):
        raise Unusable("there is nothing to read: add [mbr.incidents], [mbr.issues] or [mbr.cases]")
    return {**table, **sections, "command": command, "write_back": tuple(steps), "token_file": Path(table["token_file"]),
            "state": Path(table["state"])}


def load_settings(path: Path) -> Settings:
    try:
        with path.open("rb") as handle:
            settings = tomllib.load(handle)
    except (OSError, ValueError) as exc:
        raise Unusable(f"the settings {path} cannot be read ({type(exc).__name__})") from None
    if not isinstance(settings.get("mbr"), dict):
        raise Unusable(f"the settings {path} have no [mbr] table")
    return Settings(**_checked(settings["mbr"]))


def read_token(path: Path) -> str:
    """The credential, from a file only this account can read. A refusal names the file and never what is in it."""
    try:
        handle = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise Unusable(f"the token file {path} cannot be opened; it has to be a plain file, not a link") from None
    try:
        facts = os.fstat(handle)
        if not stat.S_ISREG(facts.st_mode):
            raise Unusable(f"the token file {path} is not a plain file")
        if facts.st_uid != os.geteuid():
            raise Unusable(f"the token file {path} belongs to another account")
        if stat.S_IMODE(facts.st_mode) & 0o077:
            raise Unusable(f"the token file {path} can be used by other accounts; give it mode 600")
        raw = os.read(handle, MAX_TOKEN + 1)
    finally:
        os.close(handle)
    token = raw.decode("utf-8", "replace").strip()
    if not token or len(raw) > MAX_TOKEN or not re.fullmatch(r"[\x21-\x7e]+", token):
        raise Unusable(f"the token file {path} does not hold one token on one line")
    return token


# -- text: what may reach the board, and how long a note may be

def mask(text: str) -> str:
    """Hide everything the board calls private, together with the word it is part of. Nothing is refused."""
    spans = []
    for _, pattern in team.PRIVATE:
        for found in pattern.finditer(text):
            start, end = found.span()
            while start > 0 and not text[start - 1].isspace():
                start -= 1
            while end < len(text) and not text[end].isspace():
                end += 1
            spans.append((start, end))
    out, at = [], 0
    for start, end in sorted(spans):
        if start >= at:
            out += [text[at:start], MASK]
        at = max(at, end)
    return "".join(out) + text[at:]


def plain(value: object, limit: int = 60) -> str:
    """A structured field as it may appear in a title: masked, then only letters, digits and a few signs, and short."""
    text = str(value) if isinstance(value, int) and not isinstance(value, bool) else mask(value) if isinstance(value, str) else ""
    return re.sub(r"[^A-Za-z0-9 ._:/+-]", "", text)[:limit].strip() or "unknown"


def strange(*parts: object, between: str = "\n") -> str:
    """What a stranger wrote, for the board's `outside` column only: masked, without control characters, and capped."""
    text = between.join(part.strip() for part in parts if isinstance(part, str) and part.strip())
    return mask("".join(c for c in text if c == "\n" or c.isprintable()))[:MAX_OUTSIDE]


def cut(text: str, limit: int = LIMIT) -> str:
    """The text, or as much of it as fits in `limit` bytes with a mark that shows it was cut."""
    raw = text.encode()
    if len(raw) <= limit:
        return text
    return raw[:limit - len(CUT.encode())].decode("utf-8", "ignore") + CUT


# -- records: what the connector keeps of an incident, an issue or a case

@dataclasses.dataclass(frozen=True)
class Record:
    """One record of Move Big Rocks. Only `outside` holds words of a stranger. The contact and the assignee are not kept."""
    kind: str
    id: str
    ref: str
    status: str    # of the incident's case, of the issue or of the case
    signal: str    # of an incident: firing, recovered or unknown
    severity: str  # the severity of an incident, the level of an issue, the priority of a case
    created: str
    title: str
    details: str
    outside: str
    case: str      # the case that notes go to; none for an issue

    def snapshot(self) -> dict:
        """The three fields the connector acts on, and the case. Never a revision or a time of change."""
        return {"status": self.status, "signal": self.signal, "severity": self.severity, "case": self.case}


def _fields(raw: object, *required: str) -> dict:
    """A record as an object with a usable identifier and the fields that decide what happens to it."""
    if not isinstance(raw, dict) or not isinstance(raw.get("id"), str) or not UUID.fullmatch(raw["id"]):
        raise Failure("contract")
    if not all(isinstance(raw.get(name), str) and raw[name].strip() for name in required):
        raise Failure("contract")
    return raw


def incident(raw: object, prefix: str) -> Record | None:
    """An incident, or nothing for a canary: a canary never comes in."""
    raw = _fields(raw, "signalState", "severity")
    if not isinstance(raw.get("canary"), bool) or not isinstance(raw.get("caseStatus", ""), str):
        raise Failure("contract")
    if raw["canary"]:
        return None
    where, part, severity, signal_ = (plain(raw.get(name)) for name in ("environment", "component", "severity", "signalState"))
    status = plain(raw["caseStatus"]) if raw.get("caseStatus") else ""
    case_id = raw.get("caseId") if isinstance(raw.get("caseId"), str) and UUID.fullmatch(raw["caseId"]) else ""
    created = plain(raw.get("createdAt"))
    # The source keeps an incident's peak severity after a critical signal
    # recovers. The board keeps its original title across subsequent updates.
    return Record("incident", raw["id"], f"{prefix}:incident:{raw['id']}", status, signal_, severity, created,
                  f"Incident: {where} {part}, initially {signal_}"[:MAX_TITLE],
                  f"Move Big Rocks incident in {where}, component {part}. Peak severity {severity}, initial signal {signal_}, "
                  f"case status {status or 'none'}. Created {created}.", "", case_id)


def issue(raw: object, prefix: str) -> Record:
    raw = _fields(raw, "status", "level")
    level, status, count = plain(raw["level"]), plain(raw["status"]), plain(raw.get("eventCount"))
    created = plain(raw.get("firstSeen"))
    return Record("issue", raw["id"], f"{prefix}:issue:{raw['id']}", status, "", level, created,
                  f"Error issue: {level}, {count} events",
                  f"Move Big Rocks issue, level {level}, status {status}, {count} events. First seen {created}, "
                  f"last seen {plain(raw.get('lastSeen'))}.", strange(raw.get("title"), raw.get("culprit")), "")


def case(raw: object, prefix: str) -> Record:
    raw = _fields(raw, "status")
    status, priority, created = plain(raw["status"]), plain(raw.get("priority")), plain(raw.get("createdAt"))
    return Record("case", raw["id"], f"{prefix}:case:{raw['id']}", status, "", priority, created,
                  f"Support case: {priority}, {status}",
                  f"Move Big Rocks case {plain(raw.get('caseID'))}, priority {priority}, status {status}, "
                  f"channel {plain(raw.get('channel'))}. Created {created}.",
                  strange(raw.get("subject"), raw.get("description"), between="\n\n"), raw["id"])


BUILD: dict[str, Callable[[object, str], Record | None]] = {"incident": incident, "issue": issue, "case": case}


def own_cases(raws: list[dict], of_incidents: set[str]) -> list[dict]:
    """Cases that stand on their own. The case of an incident comes in with its incident, not a second time."""
    return [raw for raw in raws if raw.get("category") != "incident" and raw.get("id") not in of_incidents]


def parse_ref(ref: object, prefix: str) -> tuple[str, str] | None:
    """The kind and the identifier in a ref such as mbr:case:<uuid>, or nothing when it names no record."""
    parts = ref.split(":") if isinstance(ref, str) else []
    if len(parts) == 3 and parts[0] == prefix and parts[1] in BUILD and UUID.fullmatch(parts[2]):
        return parts[1], parts[2]
    return None


# -- alerts: what an incident is about, for members who cannot look in Move Big Rocks themselves

@dataclasses.dataclass(frozen=True)
class Alerts:
    """The alerts of one incident: each name once with its status, and how many more there are that are not named."""
    named: tuple[tuple[str, str], ...]
    more: int


def alerts(shown: object) -> Alerts:
    """The alerts of an incident, from what `incidents show` printed: what fires first, then by name.

    Only the name and the status of a signal are kept, and a name only when it is a plain word that passes
    `plain` unchanged: it is shown whole or not at all, and one that looks private is not shown. A fingerprint,
    a label, an annotation or any other text of a signal is never kept."""
    evidence = shown.get("evidence") if isinstance(shown, dict) else None
    signals = evidence.get("signals") if isinstance(evidence, dict) else None
    items = signals.get("items") if isinstance(signals, dict) else None
    if not isinstance(items, list) or signals.get("next"):
        raise Failure("contract")
    states: dict[str, set[str]] = {}
    odd: set[str] = set()
    for item in items:
        name = item.get("alertName") if isinstance(item, dict) else None
        if isinstance(name, str) and WORD.fullmatch(name) and plain(name, 64) == name:  # 64 is the length of a word
            states.setdefault(name, set()).add(plain(item.get("status"), 20))
        else:
            odd.add(name if isinstance(name, str) else "")
    named = sorted(((name, "firing" if "firing" in found else min(found)) for name, found in states.items()),
                   key=lambda pair: (pair[1] != "firing", pair[0]))
    return Alerts(tuple(named[:MAX_ALERTS]), max(0, len(named) - MAX_ALERTS) + len(odd))


def alert_words(found: Alerts) -> str:
    """One sentence that lists every kept alert with its status."""
    listed = ", ".join(f"{name} is {status}" for name, status in found.named)
    if not listed:
        return f"Alerts with a name that cannot be shown here: {found.more}." if found.more else "Move Big Rocks lists no alerts for it."
    return f"Alerts: {listed}{f', and {found.more} more' if found.more else ''}."


def firing_words(found: Alerts | None) -> str:
    """The alerts that fire now, for the news that a signal fires. Nothing when they are not known."""
    names = [name for name, status in found.named if status == "firing"] if found else []
    return f" Firing now: {', '.join(names)}." if names else ""


def with_alerts(record: Record, found: Alerts | None) -> Record:
    """An incident as it goes on the board: its title names up to three firing alerts.

    `found` is nothing when the alerts could not be read, and the details say so. The title takes as many of
    the three names as fit. The details retain the status of every named alert."""
    if found is None:
        return dataclasses.replace(record, details=f"{record.details} {UNNAMED}")
    title = record.title
    names = [name for name, status in found.named if status == "firing" and record.signal == "firing"]
    for count in range(min(3, len(names)), 0, -1):
        rest = len(names) - count
        wider = f"{record.title}: {', '.join(names[:count])}{f' and {rest} more' if rest else ''}"
        if len(wider) <= MAX_TITLE:
            title = wider
            break
    return dataclasses.replace(record, title=title, details=f"{record.details} {alert_words(found)}")


# -- decisions: what a round does with what it read

def case_closed(snap: dict) -> bool:
    """Whether the case itself is resolved or closed, whatever its signal does."""
    return snap.get("status") in ("resolved", "closed")


def is_closed(kind: str, snap: dict) -> bool:
    """Closed where the record lives. Only an explicit status says so, never that a record is missing from a list.

    An incident is closed only when its case is resolved or closed and its signal explicitly recovered."""
    if kind == "issue":
        return snap.get("status") == "resolved"
    return case_closed(snap) and (kind != "incident" or snap.get("signal") == "recovered")


def is_active(kind: str, snap: dict, settings: Settings) -> bool:
    """Worth an item when none is open: an incident that is not closed, a case or an issue that is asked for."""
    if kind == "incident":
        return not is_closed(kind, snap)
    if kind == "issue":
        return snap.get("status") == "unresolved" and snap.get("severity") in (settings.issues or {}).get("levels", [])
    return snap.get("status") in (settings.cases or {}).get("statuses", [])


def is_again(kind: str, was: dict, now: dict, settings: Settings) -> bool:
    """The record came back: a signal fires again, a closed case is open again, an issue is unresolved again."""
    if kind == "incident":
        return (was.get("signal") != "firing" and now["signal"] == "firing") or (case_closed(was) and not case_closed(now))
    return not is_active(kind, was, settings)


def changes(kind: str, was: dict, now: dict) -> list[str]:
    """What changed among the three fields the connector acts on, in words."""
    names = {"incident": ("the case status", "the peak severity"), "issue": ("the status", "the level"),
             "case": ("the status", "the priority")}[kind]
    pairs = (("the signal", "signal"),) if kind == "incident" else ()
    return [f"{name} went from {was.get(key) or 'none'} to {now[key] or 'none'}"
            for name, key in (*pairs, (names[0], "status"), (names[1], "severity")) if was.get(key) != now[key]]


@dataclasses.dataclass
class Plan:
    """What a round means to do on the board. Nothing here is remembered until the board took it."""
    add: list[Record] = dataclasses.field(default_factory=list)
    note: list[tuple[Record, str]] = dataclasses.field(default_factory=list)
    close: list[tuple[Record, str]] = dataclasses.field(default_factory=list)
    remember: dict[str, dict] = dataclasses.field(default_factory=dict)  # seen, and nothing to do about it
    fires: set[str] = dataclasses.field(default_factory=set)  # noted incidents whose signal went to firing: the news names the alerts
    backlog: dict | None = None  # the issues that were there at the first run: count, levels, known
    later: int = 0               # new records left for a next round by max_new


def differs(was: dict, now: dict) -> bool:
    """Whether what was remembered of a record is no longer so: a fact changed, or it was thought gone and is there."""
    return bool(was.get("gone")) or any(was.get(key) != value for key, value in now.items())


def remembered(kind: str, was: dict | None, now: dict, **marks: object) -> dict:
    """What is kept of a record that was read as `now`: its facts, and the marks that still hold.

    `named` says whether the item of an incident was told its alert names. `kept` is the number of the finding
    the board kept open when it was told that the record is closed. It holds while the record stays closed, so
    the same closure is told once. A record that was read is not gone."""
    was = was or {}
    keep = {key: was[key] for key in ("named", "signals", "kept") if key in was and (key != "kept" or is_closed(kind, now))}
    return {**keep, **now, **marks}


def _with_item(plan: Plan, record: Record, was: dict | None, item: int) -> None:
    """A record with an open item: closed outside closes it, a change is news on it, and nothing else touches it.

    The board keeps a finding open when it is told of the closure. Once this item was told, the same closed
    record does not ask again."""
    now = record.snapshot()
    what = {"incident": f"case of this incident is {now['status']} there and its signal is {now['signal']}",
            "issue": f"issue is {now['status']} there", "case": f"case is {now['status']} there"}[record.kind]
    closed = is_closed(record.kind, now)
    if closed and not (was is not None and was.get("kept") == item):
        plan.close.append((record, f"Move Big Rocks: the {what}. Closed from outside, not by the team."))
    elif was is None:
        plan.remember[record.ref] = now
    elif not closed and (changed := changes(record.kind, was, now)):
        incident_ = record.kind == "incident"
        stays = ""
        if incident_ and case_closed(now) and not case_closed(was):
            stays = STAYS if now["signal"] == "firing" else " Recovery is unconfirmed, so the item stays open."
        plan.note.append((record, f"Move Big Rocks: {'; '.join(changed)}. This is news from outside, not a check.{stays}"))
        if incident_ and was.get("signal") != "firing" and now["signal"] == "firing":
            plan.fires.add(record.ref)
    elif differs(was, now):
        plan.remember[record.ref] = now


def decide(read: dict[str, list[Record]], seen: dict[str, dict], open_refs: dict[str, int], settings: Settings,
           baselined: bool) -> Plan:
    """What to do with the records of the kinds that were read in full this round.

    `seen` is what was remembered of each record, `open_refs` the refs with an open item and the number of that
    item. A record becomes an item when it is active, has no open item, and is new or came back. A kind that is
    not in `read` is left alone. What is new comes in this order: a signal that fires, then the most severe,
    then the oldest, then by ref."""
    plan, fresh = Plan(), []
    counting = "issue" in read and not baselined
    if counting:
        plan.backlog = {"count": 0, "levels": {}, "known": {}}
    for kind, records in read.items():
        for record in records:
            now, was = record.snapshot(), seen.get(record.ref)
            if record.ref in open_refs:
                _with_item(plan, record, was, open_refs[record.ref])
            elif kind == "issue" and counting and is_active(kind, now, settings):
                levels = plan.backlog["levels"]
                levels[record.severity] = levels.get(record.severity, 0) + 1
                plan.backlog["count"] += 1
                plan.backlog["known"][record.ref] = now
            elif is_active(kind, now, settings) and (was is None or is_again(kind, was, now, settings)):
                fresh.append(record)
            elif was is None or differs(was, now):
                plan.remember[record.ref] = now
    fresh.sort(key=lambda record: (record.signal != "firing", RANK.get(record.severity, 3), record.created, record.ref))
    plan.add, plan.later = fresh[:settings.max_new], max(0, len(fresh) - settings.max_new)
    return plan


def backlog_item(backlog: dict) -> tuple[str, str]:
    """The title and the details of the one item that stands for the issues of before the connector started."""
    count = backlog["count"]
    levels = ", ".join(f"{level} {number}" for level, number in sorted(backlog["levels"].items()))
    return (f"Error backlog in Move Big Rocks: {count} unresolved issue{'' if count == 1 else 's'}",
            f"By level: {levels}. They were there before the connector started, so they are not brought in one by one. "
            "An issue that is new from now on comes in on its own.")


def note_text(entry: dict) -> str:
    """The internal note for one step of a member: who did what, on which item, their words, and the finding's step."""
    lines = [f"Workboard, item {entry['item']} ({entry['kind']}): {entry['member']} {DID.get(entry['action'], 'changed it')}."]
    if str(entry.get("body") or "").strip():
        lines.append(str(entry["body"]).strip())
    if entry.get("step"):
        lines.append(f"Step now: {entry['step']}.")
    return cut("\n".join(lines))


def resolve_reason(entry: dict, firing: bool) -> str:
    """Why the case may be resolved: the evidence the item was closed with, and whether the signal still fired."""
    tail = STILL_FIRING if firing else ""
    reason = f"Closed on the Workboard team board by {entry['member']} (item {entry['item']}): {str(entry.get('body') or '').strip()}"
    return cut(reason, LIMIT - len(tail.encode())) + tail


# -- the edge to Move Big Rocks: the `mbr` tool, run as a child

def allowed(argv: list[str]) -> bool:
    """Whether this is one of the only argument lists the connector hands to the `mbr` tool: a read, or
    `operations prepare` or `operations propose` with its input in a file."""
    if not isinstance(argv, list) or len(argv) < 5 or not all(isinstance(word, str) and word for word in argv):
        return False
    shape = SHAPES.get((argv[0], argv[1]))
    if not shape or argv[-1] != "--json":
        return False
    ids, flags = shape
    rest = argv[2:-1]
    if len(rest) < ids or not all(UUID.fullmatch(word) for word in rest[:ids]) or (len(rest) - ids) % 2:
        return False
    names, values = rest[ids::2], rest[ids + 1::2]
    if len(set(names)) != len(names) or not set(names) <= flags | {"--workspace"} or "--workspace" not in names:
        return False
    if argv[0] == "operations" and argv[1] != "wait" and "--input-file" not in names:
        return False
    return not any(value.startswith("-") for value in values)


def classify(exit_code: int, out: str, err: str) -> Failure:
    """Give a failed call of the `mbr` tool one of the stable codes. Its own words are read and then dropped."""
    remote = ""
    with suppress(ValueError, KeyError, TypeError):
        code = json.loads(err)["error"]["code"]
        remote = code if isinstance(code, str) else ""
    if remote in DEFINITE:
        return Failure(DEFINITE[remote], remote, uncertain=False)
    if remote in ("deadline_exceeded", "request_canceled"):
        return Failure("unreachable", remote)
    if remote in REMOTE:
        return Failure("other", remote)
    text = err.lower()
    if re.search(r"\b(401|403)\b|unauthenticated|unauthorized|forbidden|missing credentials", text):
        return Failure("auth", uncertain=False)
    if re.search(r"\b404\b|not[ _]found", text):
        return Failure("other", "not_found", uncertain=False)
    if re.search(r"/v\d+ is unavailable", text):
        return Failure("unsupported")
    if "invalid response" in text or "exceeds limit" in text:
        return Failure("contract")
    if "unavailable" in text or "timed out" in text or "timeout" in text:
        return Failure("unreachable")
    if exit_code == 2:  # the tool did not take the command line: nothing was sent
        return Failure("contract", uncertain=False)
    return Failure("other")


def _object(out: str) -> dict:
    """The JSON object a successful call printed. Anything else is not the contract the connector knows."""
    if len(out) > MAX_OUTPUT:
        raise Failure("contract")
    try:
        value = json.loads(out)
    except ValueError:
        raise Failure("contract") from None
    if not isinstance(value, dict):
        raise Failure("contract")
    return value


def _items(value: object) -> list[dict]:
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise Failure("contract")
    return value


def _cursor(flag: str, value: object) -> list[str]:
    """The flag and the value that ask for the next page, or nothing when this was the last one."""
    if value is None or value == "" or value is False:
        return []
    text = str(value)
    if isinstance(value, bool) or not isinstance(value, (str, int)) or text.startswith("-") or len(text) > 512:
        raise Failure("contract")
    return [flag, text]


def _incident_page(out: dict) -> tuple[list[dict], list[str]]:
    box = out.get("incidents") if isinstance(out.get("incidents"), dict) else {}
    return _items(box.get("items")), _cursor("--after", box.get("next"))


def _issue_page(out: dict) -> tuple[list[dict], list[str]]:
    box = out.get("issues") if isinstance(out.get("issues"), dict) else {}
    return _items(box.get("items")), _cursor("--offset", box.get("nextOffset"))


def _case_page(out: dict) -> tuple[list[dict], list[str]]:
    info = out.get("pageInfo") if isinstance(out.get("pageInfo"), dict) else {}
    if info.get("hasNextPage") and not info.get("endCursor"):
        raise Failure("contract")
    return _items(out.get("cases")), _cursor("--after", info.get("endCursor") if info.get("hasNextPage") else None)


PAGE = {"incidents": _incident_page, "issues": _issue_page, "cases": _case_page}


class Tool:
    """The `mbr` command-line tool as a child process: an argument list, never a shell, a timeout on every call,
    and an environment of five names. The token is in that environment and nowhere else."""

    def __init__(self, settings: Settings, token: str, run: Callable = subprocess.run):
        self.settings, self._run = settings, run
        self._env = {"PATH": os.environ.get("PATH", os.defpath), "HOME": os.environ.get("HOME", "/"),
                     "MBR_URL": settings.url, "MBR_WORKSPACE_ID": settings.workspace, "MBR_TOKEN": token}

    def run(self, argv: list[str], timeout: float | None = None) -> tuple[int, str, str]:
        """Run one allowed command and return its exit code and what it printed. Nothing else is ever run."""
        if not allowed(argv):
            raise Failure("other", uncertain=False)
        try:
            done = self._run([self.settings.command, *argv], env=self._env, stdin=subprocess.DEVNULL, capture_output=True,
                             text=True, encoding="utf-8", errors="replace", check=False,
                             timeout=timeout or self.settings.timeout_seconds)
        except subprocess.TimeoutExpired:
            raise Failure("unreachable") from None
        except OSError:
            raise Failure("other", uncertain=False) from None
        return done.returncode, done.stdout or "", done.stderr or ""

    def call(self, argv: list[str]) -> dict:
        code, out, err = self.run(argv)
        if code != 0:
            raise classify(code, out, err)
        return _object(out)

    def pages(self, group: str, flags: list[str]) -> list[dict]:
        """Every page of one list. A page that fails fails the list: half a list is never used."""
        items: list[dict] = []
        cursor: list[str] = []
        for _ in range(MAX_PAGES):
            out = self.call([group, "list", "--workspace", self.settings.workspace, *flags, "--limit", "100", *cursor, "--json"])
            page, cursor = PAGE[group](out)
            items += page
            if not cursor:
                return items
        raise Failure("other")

    def show(self, kind: str, id_: str) -> object:
        """One record, read by its identifier."""
        less = ["--thread-limit", "1", "--attachment-limit", "1"] if kind == "case" else []
        out = self.call([SECTION[kind], "show", id_, "--workspace", self.settings.workspace, *less, "--json"])
        if kind == "incident":
            return out.get("incident")
        if kind == "issue":
            return out["evidence"].get("issue") if isinstance(out.get("evidence"), dict) else None
        return out

    def alerts(self, id_: str) -> Alerts:
        """The alerts of one incident, read with `incidents show`."""
        return alerts(self.call(["incidents", "show", id_, "--workspace", self.settings.workspace, "--json"]))

    def operation(self, action: str, body: dict) -> dict:
        """`operations prepare` or `operations propose` of a note or a resolve. The body goes through a file
        that only this account can read and that is removed afterwards."""
        capability = body.get("capability") if isinstance(body, dict) else None
        fields = CAPABILITIES.get(capability) if isinstance(capability, str) else None
        given = body.get("input") if fields else None
        if action not in ("prepare", "propose") or not isinstance(given, dict) or set(given) != fields:
            raise Failure("other", uncertain=False)
        if not isinstance(given["case_id"], str) or not UUID.fullmatch(given["case_id"]):
            raise Failure("other", uncertain=False)
        try:
            handle, name = tempfile.mkstemp(prefix="workboard-mbr-", suffix=".json", dir=self.settings.state.parent)
        except OSError:
            raise Failure("other", uncertain=False) from None
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as file:
                json.dump(body, file)
            return self.call(["operations", action, "--input-file", name, "--workspace", self.settings.workspace, "--json"])
        finally:
            with suppress(FileNotFoundError):
                os.unlink(name)

    def settled(self, operation: object) -> str:
        """Wait a bounded time for an accepted operation and return the state it ended in."""
        if not isinstance(operation, str) or not UUID.fullmatch(operation):
            raise Failure("contract")
        seconds = max(1, int(min(self.settings.timeout_seconds, 20)))
        code, out, err = self.run(["operations", "wait", operation, "--workspace", self.settings.workspace,
                                   "--timeout", f"{seconds}s", "--json"], timeout=seconds + 10)
        with suppress(ValueError, KeyError, TypeError):
            state = json.loads(out)["operation"]["state"]
            if (code == 0 and state == "succeeded") or state in ("failed", "canceled"):
                return state
        raise classify(code, out, err) if code != 0 else Failure("contract")


# -- the connector's own memory

def load_state(path: Path) -> dict:
    """What the connector remembers between rounds, or a fresh memory when there is no file yet."""
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return json.loads(json.dumps(FRESH))
    except (OSError, ValueError):
        state = None
    kinds = {"board": str, "prefix": str, "cursor": int, "seen": dict, "baselined": bool, "writing": dict,
             "failed_rounds": int, "down": str, "open": list, "turn": int}
    if not isinstance(state, dict) or state.get("version") != 1 or not all(isinstance(state.get(k), t) for k, t in kinds.items()):
        raise Unusable(f"the state file {path} is not what the connector wrote; move it away to start from nothing")
    return state


def save_state(path: Path, state: dict) -> None:
    """Replace the state file in one step, readable by this account only."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(prefix=".state-", dir=path.parent)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            json.dump(state, file, indent=1, sort_keys=True)
            file.flush()
            os.fsync(file.fileno())
        os.replace(name, path)
    except BaseException:
        with suppress(FileNotFoundError):
            os.unlink(name)
        raise


# -- the connector: one round after another

class Connector:
    """Rounds of the connector over its settings, its memory and its two edges."""

    def __init__(self, settings: Settings, run: Callable = subprocess.run, ask: Callable = team.request):
        self.settings, self._run, self._ask = settings, run, ask
        self.state = load_state(settings.state)
        self.summary: dict = {}
        self.why = ""                 # more about a failed round, for the journal: a refusal of the board in its own
                                      # words, or the kind and the place of a mistake in the connector itself
        self._open: dict[str, int] = {}  # the refs with an open item and its number, as the board said this round
        self._shows = 0                  # single records read this round, of the MAX_SHOWS a round may read
        self._names: dict[str, Alerts | None] = {}  # the alerts of each incident that was asked about this round
        self._unread = False             # an alert read failed this round, so the others wait for the next

    # ---- small pieces

    def _begin(self) -> None:
        self.summary = {"ok": True, "failures": [], "added": [], "noted": [], "closed": [], "written": [], "later": 0}
        self.why, self._open, self._shows, self._names, self._unread = "", {}, 0, {}, False
        try:
            self.tool = Tool(self.settings, read_token(self.settings.token_file), self._run)
        except Unusable:
            raise Failure("auth", uncertain=False) from None

    def _failed(self, failure: Failure) -> None:
        """Count a failure of this round under its code, and keep the first refusal of the board for the journal."""
        code = failure.code if failure.code in CODES else "other"
        if code not in self.summary["failures"]:
            self.summary["failures"].append(code)
        if failure.said and not self.why:
            self.why = f"the board said: {failure.said}"

    def _save(self) -> None:
        save_state(self.settings.state, self.state)

    def board(self, verb: str, **args: object) -> dict:
        """One request to the board. A refusal keeps the board's words; anything else is the board out of reach."""
        try:
            reply = self._ask(verb, args, self.settings.socket)
        except team.Refused as refused:
            raise Failure("board", "refused", uncertain=False, said=str(refused)) from None
        except (OSError, ValueError, KeyError, TypeError):
            raise Failure("board") from None
        if not isinstance(reply, dict):
            raise Failure("board")
        return reply

    def _tell(self, verb: str, **args: object) -> dict | None:
        """News or closure for the board, and its answer. A refusal fails this one thing and gives nothing; a
        board out of reach ends the round."""
        try:
            return self.board(verb, **args)
        except Failure as failure:
            if failure.remote != "refused":
                raise
            self._failed(failure)
            return None

    def _remember(self, record: Record, **marks: object) -> None:
        """Keep what a record is now, once the board took what there was to say about it."""
        seen = self.state["seen"]
        seen[record.ref] = remembered(record.kind, seen.get(record.ref), record.snapshot(), **marks)

    # ---- one round

    def round(self) -> dict:
        """Read both sides, carry what is new each way, and remember it. A round never raises: what went wrong is
        in its summary as codes."""
        try:
            self._begin()
            self._round()
        except Failure as failure:
            self._failed(failure)
        except Exception as exc:  # a mistake in the connector itself must not end the loop; it is named and counted
            where = traceback.extract_tb(exc.__traceback__)[-1]
            self.why = f"{type(exc).__name__} at {Path(where.filename).name}:{where.lineno}"
            self._failed(Failure("other"))
        self._after()
        return self.summary

    def _round(self) -> None:
        reply = self._meet(self.board("outside_log", after=self.state["cursor"]))
        open_refs = self._open = {entry["ref"]: entry["item"] for entry in reply["open"]}
        read, gone = self._read(open_refs)
        plan = decide(read, self.state["seen"], open_refs, self.settings, self.state["baselined"])
        self._inward(plan, gone, open_refs)
        if "incident" in read:  # when the list of incidents failed, their alerts are not asked for either
            self._name_later(open_refs)
            if (self.state["turn"] + 1) % 5 == 0:
                self._refresh(read["incident"], open_refs)
        self.state.update(open=sorted((set(open_refs) | set(self.summary["added"])) - set(self.summary["closed"])),
                          turn=self.state["turn"] + 1)
        self._save()
        self._outward(reply["log"])

    def _meet(self, reply: dict) -> dict:
        """Check what the board answered, and start its log from the beginning when it is another board than before."""
        if not (isinstance(reply.get("board"), str) and re.fullmatch(r"[0-9A-Za-z]{1,64}", reply["board"])
                and isinstance(reply.get("prefix"), str) and team.PREFIX.fullmatch(reply["prefix"])
                and isinstance(reply.get("log"), list) and isinstance(reply.get("open"), list)
                and all(isinstance(entry, dict) and isinstance(entry.get("ref"), str) and isinstance(entry.get("item"), int)
                        for entry in reply["open"])):
            raise Failure("board")
        known = self.state["board"]
        self.state.update(board=reply["board"], prefix=reply["prefix"])
        if known and known != reply["board"]:
            self.state.update(cursor=0, writing={})
            return self._meet(self.board("outside_log", after=0))
        return reply

    # ---- reading Move Big Rocks

    def _listed(self, kind: str, of_incidents: set[str]) -> list[Record]:
        """Every record of one kind that the settings ask for. Nothing when the kind is not asked for."""
        section, prefix, found = getattr(self.settings, SECTION[kind]), self.state["prefix"], {}
        for word in (section or {}).get(LISTED[SECTION[kind]], []):
            flags = {"incident": ["--environment", word], "issue": ["--status", "unresolved", "--level", word],
                     "case": ["--status", word]}[kind]
            raws = self.tool.pages(SECTION[kind], flags)
            for raw in own_cases(raws, of_incidents) if kind == "case" else raws:
                record = BUILD[kind](raw, prefix)
                if record:
                    found[record.ref] = record
        return list(found.values())

    def _shown(self, kind: str, id_: str) -> Record | None:
        record = BUILD[kind](self.tool.show(kind, id_), self.state["prefix"])
        if record and record.id != id_:
            raise Failure("contract")
        return record

    def _read(self, open_refs: dict[str, int]) -> tuple[dict[str, list[Record]], list[str]]:
        """The records of each kind that could be read in full, and the refs Move Big Rocks no longer shows.

        A kind whose list failed is left out for this round. A record with an open item, or one that was active
        when last seen, is read on its own when no list holds it: its status is read, never concluded."""
        seen, prefix = self.state["seen"], self.state["prefix"]
        read: dict[str, list[Record]] = {}
        of_incidents = {snap["case"] for ref, snap in seen.items() if ref.startswith(f"{prefix}:incident:") and snap.get("case")}
        for kind in ("incident", "case", "issue"):
            try:
                read[kind] = self._listed(kind, of_incidents)
            except Failure as failure:
                self._failed(failure)
                if failure.code == "auth":
                    break
            of_incidents |= {record.case for record in read.get("incident", []) if record.case}
        have = {record.ref for records in read.values() for record in records}
        wanted = [ref for ref in sorted(set(open_refs) | set(seen)) if ref not in have and self._wants(ref, open_refs, read)]
        first = self.state["turn"] * MAX_SHOWS % max(1, len(wanted))  # when there are too many for one round, each gets its turn
        gone: list[str] = []
        for ref in (wanted[first:] + wanted[:first])[:MAX_SHOWS]:
            kind, id_ = parse_ref(ref, prefix)
            self._shows += 1
            try:
                record = self._shown(kind, id_)
            except Failure as failure:
                if failure.remote == "not_found":
                    gone.append(ref)
                else:
                    self._failed(failure)
                continue
            if record:
                read[kind].append(record)
        return read, gone

    def _wants(self, ref: str, open_refs: dict[str, int], read: dict[str, list[Record]]) -> bool:
        """Whether a record no list holds is read on its own: it has an open item, or it was active when last seen."""
        named = parse_ref(ref, self.state["prefix"])
        if not named or named[0] not in read:
            return False
        snap = self.state["seen"].get(ref, {})
        return ref in open_refs or (not snap.get("gone") and is_active(named[0], snap, self.settings))

    # ---- inward: Move Big Rocks to the board

    def _add(self, again: bool, **item: object) -> str:
        """Add an item. `added`, or `known` when the board has or had an item for this record, or nothing."""
        try:
            self.board("add", **{key: value for key, value in item.items() if value}, **({"again": True} if again else {}))
        except Failure as failure:
            if failure.remote != "refused":
                raise
            if team.COVERED in failure.said or team.CLOSED_BEFORE in failure.said:
                return "known"
            self._failed(failure)
            return ""
        self.summary["added"].append(item["ref"])
        return "added"

    def _alerts(self, id_: str) -> Alerts | None:
        """The alerts of an incident, asked once a round. Nothing when the read failed, when another alert read
        failed before it this round, or when the round has no single read left: the names then follow as news
        in a later round, and what has to be said about the incident is said without them."""
        if id_ not in self._names:
            found = None
            if not self._unread and self._shows < MAX_SHOWS:
                self._shows += 1
                try:
                    found = self.tool.alerts(id_)
                except Failure as failure:
                    self._failed(failure)
                    self._unread = True
            self._names[id_] = found
        return self._names[id_]

    def _inward(self, plan: Plan, gone: list[str], open_refs: dict[str, int]) -> None:
        seen = self.state["seen"]
        for ref, now in plan.remember.items():
            seen[ref] = remembered(parse_ref(ref, self.state["prefix"])[0], seen.get(ref), now)
        for record, reason in plan.close:
            self._close(record, reason, open_refs[record.ref])
        for record, text in plan.note:
            self._news(record, text, record.ref in plan.fires)
        for ref in gone:
            self._gone(ref, ref in open_refs)
        for record in plan.add:
            self._bring(record)
        self.summary["later"] = plan.later
        if plan.backlog is not None:
            self._backlog(plan.backlog)

    def _news(self, record: Record, text: str, fires: bool) -> None:
        """A change of a record with an open item. When a signal went to firing, the news names what fires now.
        That does not stand for the list of all its alerts, which an item that was not told them still gets."""
        found = self._alerts(record.id) if fires else None
        fire = firing_words(found)
        if self._tell("outside_note", ref=record.ref, text=text + fire) is not None:
            self._remember(record, **({"signals": alert_words(found)} if found else {}))
            self.summary["noted"].append(record.ref)

    def _bring(self, record: Record) -> None:
        """A record becomes an item. An incident says which alerts it is about, and it is never held back for
        them: when they cannot be read, the item says so and `named` stays false until a later round told them."""
        marks: dict = {}
        if record.kind == "incident":
            found = self._alerts(record.id)
            record, marks = with_alerts(record, found), {"named": found is not None}
            if found:
                marks["signals"] = alert_words(found)
        to = (getattr(self.settings, SECTION[record.kind]) or {}).get("to")
        did = self._add(record.ref in self.state["seen"], kind=KIND[record.kind], title=record.title, details=record.details,
                        ref=record.ref, outside=record.outside, to=to)
        if did:
            self.state["seen"][record.ref] = {**record.snapshot(), **(marks if did == "added" else {})}

    def _name_later(self, open_refs: dict[str, int]) -> None:
        """Open incident items that were not told their alert names get them once, as news."""
        for ref in sorted(open_refs):
            named, snap = parse_ref(ref, self.state["prefix"]), self.state["seen"].get(ref)
            if not named or named[0] != "incident" or not snap or snap.get("named") or snap.get("gone") or ref in self.summary["closed"]:
                continue
            found = self._alerts(named[1])
            if found is not None and self._tell("outside_note", ref=ref, text=NAMED_LATER + alert_words(found)) is not None:
                snap.update(named=True, signals=alert_words(found))
                self.summary["noted"].append(ref)

    def _refresh(self, incidents: list[Record], open_refs: dict[str, int]) -> None:
        """A new alert may join a still-firing incident. Rotate within the existing single-read budget."""
        seen = self.state["seen"]
        active = sorted(r.ref for r in incidents if r.ref in open_refs and r.signal == "firing"
                        and seen.get(r.ref, {}).get("named") and r.id not in self._names)
        first = self.state["turn"] // 5 % max(1, len(active))
        for ref in active[first:] + active[:first]:
            if self._shows >= MAX_SHOWS or self._unread:
                break
            found = self._alerts(parse_ref(ref, self.state["prefix"])[1])
            if not found or seen[ref].get("signals") == alert_words(found):
                continue
            text = "Move Big Rocks incident detail. " + alert_words(found)
            if self._tell("outside_note", ref=ref, text=text) is not None:
                seen[ref]["signals"] = alert_words(found)
                self.summary["noted"].append(ref)

    def _close(self, record: Record, reason: str, item: int) -> None:
        """Say that the record was closed where it lives. The board closes the item, or keeps it when it is a
        finding: then the finding was told, which is news and no closure, and it is not told again."""
        reply = self._tell("outside_close", ref=record.ref, reason=reason)
        if reply is None:
            return
        kept = reply.get("kept") is True
        self._remember(record, **({"kept": item} if kept else {}))
        self.summary["noted" if kept else "closed"].append(record.ref)

    def _gone(self, ref: str, has_item: bool) -> None:
        """A record Move Big Rocks no longer shows closes nothing. It is said once on its open item."""
        known = self.state["seen"].get(ref, {})
        if known.get("gone"):
            return
        if not has_item or self._tell("outside_note", ref=ref, text=GONE) is not None:
            self.state["seen"][ref] = {**known, "gone": True}
            if has_item:
                self.summary["noted"].append(ref)

    def _backlog(self, backlog: dict) -> None:
        """The first run: the issues that were already there become one item, and are known from then on."""
        if backlog["count"]:
            title, details = backlog_item(backlog)
            if not self._add(False, kind="chore", title=title, details=details, ref=f"{self.state['prefix']}:issues:backlog",
                             to=(self.settings.issues or {}).get("to")):
                return
        self.state["seen"].update(backlog["known"])
        self.state["baselined"] = True

    # ---- outward: the board to Move Big Rocks

    def _outward(self, entries: list) -> None:
        """Write what members did, one log entry after another. The place in the log moves on only when the
        writes of an entry are known to be there, or are known to have been refused for good."""
        for entry in entries:
            if not (isinstance(entry, dict) and all(isinstance(entry.get(key), int) for key in ("id", "item"))
                    and all(isinstance(entry.get(key), str) for key in ("member", "action", "ref", "kind"))):
                raise Failure("board")
            try:
                self._carry(entry)
            except Failure as failure:
                self._failed(failure)
                if failure.remote not in FOR_GOOD:
                    self._save()  # the same entry, with the same key and the same words, in the next round
                    return
                what = "the request to resolve the case" if failure.part == "resolve" else "the note"
                self.board("outside_note", item=entry["item"], text=f"Move Big Rocks did not take {what} about "
                           f"log entry {entry['id']} ({failure.remote}). It is not sent again.")
            self.state.update(cursor=entry["id"], writing={})
            self._save()

    def _carry(self, entry: dict) -> None:
        """One log entry: a note on the case for a step that is written back, and a proposal to resolve the
        case when the step closed the item and the case is not resolved or closed already. An item linked to
        an issue, or to no case, is passed over."""
        named = parse_ref(entry["ref"], self.state["prefix"])
        note = entry["action"] in self.settings.write_back
        resolve = self.settings.propose_resolve and entry["action"] in CLOSES
        if not named or named[0] == "issue" or not (note or resolve):
            return
        case_id = named[1] if named[0] == "case" else self._case_of(entry["ref"], named[1])
        if not case_id:
            return
        writing = self.state["writing"]
        if writing.get("log") != entry["id"]:
            writing = self.state["writing"] = {"log": entry["id"], "done": []}
        key = f"workboard-{self.state['board']}-{entry['id']}"
        if note and "note" not in writing["done"]:
            self._deliver("note", "case.note", {"case_id": case_id, "body": note_text(entry)}, key)
        snap = self.state["seen"].get(entry["ref"], {})
        if resolve and "resolve" not in writing["done"] and not case_closed(snap):  # the case itself, whatever its signal does
            reason = resolve_reason(entry, snap.get("signal") == "firing")
            if self._deliver("resolve", "case.resolve", {"case_id": case_id, "override_reason": reason}, f"{key}-resolve") == "exists":
                writing["done"].append("told")
        if resolve and "resolve" in writing["done"] and "told" not in writing["done"]:
            self.board("outside_note", item=entry["item"], text=ASKED)
            writing["done"].append("told")

    def _case_of(self, ref: str, id_: str) -> str:
        """The case of an incident: as remembered, or read from Move Big Rocks."""
        known = self.state["seen"].get(ref, {}).get("case")
        if known:
            return known
        record = self._shown("incident", id_)
        return record.case if record else ""

    def _deliver(self, part: str, capability: str, given: dict, key: str) -> str:
        """Write one proposal through prepare and propose, and return the state it is known to be in.

        The exact proposal is saved before it is proposed, and a saved one is proposed again word for word, so
        an answer that was lost never becomes a second write and a second key is never made for a log entry.
        `exists` means Move Big Rocks already has an operation under this key."""
        try:
            operation = self._proposed(part, capability, given, key)
            state = "exists" if operation is None else self._ended(operation)
        except Failure as failure:
            failure.part = part
            raise
        if operation is not None:
            self.summary["written"].append(key)
        self.state["writing"]["done"].append(part)
        self._save()
        return state

    def _proposed(self, part: str, capability: str, given: dict, key: str) -> dict | None:
        """The answer to the proposal, or nothing when Move Big Rocks already has an operation under its key."""
        writing = self.state["writing"]
        for attempt in (1, 2):
            if part not in writing:
                revisions = self.tool.operation("prepare", {"capability": capability, "input": given}).get("revisions")
                if not isinstance(revisions, list):
                    raise Failure("contract")
                writing[part] = {"capability": capability, "input": given, "idempotency_key": key, "revisions": revisions}
                self._save()
            try:
                return self.tool.operation("propose", writing[part])
            except Failure as failure:
                if failure.remote == "conflict":
                    return None
                if failure.remote != "precondition_failed" or attempt == 2:
                    raise
                del writing[part]  # refused as stale, so nothing was accepted: prepare again under the same key
        raise Failure("other")

    def _ended(self, operation: dict) -> str:
        """The state a proposed operation is known to be in: written, or waiting for a person's approval."""
        state = operation.get("state")
        if state in ("accepted", "running", "retry_wait"):
            state = self.tool.settled(operation.get("id"))
        if state in ("failed", "canceled"):
            raise Failure("other", state, uncertain=False)
        if state not in ("succeeded", "awaiting_approval"):
            raise Failure("other")
        return state

    # ---- after a round, and a dry run

    def _after(self) -> None:
        """Count failed rounds, say so on the board after a refused credential or three in a row, and say when
        Move Big Rocks answers again. Members close that item; the connector does not."""
        state, failures = self.state, self.summary["failures"]
        self.summary["ok"] = not failures
        state["failed_rounds"] = state["failed_rounds"] + 1 if failures else 0
        ref = f"{state['prefix']}:connector:down"
        try:
            if failures and not state["down"] and state["prefix"] and ("auth" in failures or state["failed_rounds"] >= 3):
                code = "auth" if "auth" in failures else failures[0]
                if self._add(True, kind="incident", title=f"Move Big Rocks connector is down: {code}", details=DOWN[code], ref=ref):
                    state["down"] = code
            elif not failures and state["down"]:
                if ref in self._open:  # when members closed the item already, there is nothing to add the news to
                    self.board("outside_note", ref=ref, text=BACK)
                    self.summary["noted"].append(ref)
                state["down"] = ""
        except Failure:
            pass  # the board did not take it: the next round tries again, and a board out of reach shows the connector as quiet
        with suppress(OSError):
            self._save()

    def dry(self) -> dict:
        """What a round would do, from what Move Big Rocks says now and what was last known of the board.
        The board is not asked, nothing is written anywhere, and the state file is not touched."""
        self.state["prefix"] = self.state["prefix"] or "mbr"
        try:
            self._begin()
            open_refs = {ref: self.state["seen"].get(ref, {}).get("kept", 0) for ref in self.state["open"]}
            read, gone = self._read(open_refs)
            plan = decide(read, self.state["seen"], open_refs, self.settings, self.state["baselined"])
        except Failure as failure:
            self._failed(failure)
            plan, gone, open_refs = Plan(), [], {}
        titled = [with_alerts(r, self._alerts(r.id)) if r.kind == "incident" else r for r in plan.add]  # a read, as a round does
        add = [{"ref": r.ref, "kind": KIND[r.kind], "title": r.title, "to": (getattr(self.settings, SECTION[r.kind]) or {}).get("to"),
                "with_text_from_outside": bool(r.outside)} for r in titled]
        if plan.backlog and plan.backlog["count"]:
            add.append({"ref": f"{self.state['prefix']}:issues:backlog", "kind": "chore", "title": backlog_item(plan.backlog)[0],
                        "to": (self.settings.issues or {}).get("to"), "with_text_from_outside": False})
        notes = [{"ref": r.ref, "text": text} for r, text in plan.note]
        notes += [{"ref": ref, "text": GONE} for ref in gone if ref in open_refs and not self.state["seen"].get(ref, {}).get("gone")]
        writing = self.state["writing"]
        return {"add": add, "note": notes, "close": [{"ref": r.ref, "reason": reason} for r, reason in plan.close],
                "write": [{"capability": writing[part]["capability"], "case_id": writing[part]["input"].get("case_id"),
                           "idempotency_key": writing[part]["idempotency_key"]}
                          for part in ("note", "resolve") if part in writing and part not in writing.get("done", [])],
                "later": plan.later, "failures": self.summary["failures"],
                "not_known": f"what members did after log entry {self.state['cursor']}: a dry run does not ask the board"}


def line(summary: dict, why: str = "") -> str:
    """One round in one line, for the journal: codes and counts, and never a word of Move Big Rocks."""
    head = "ok" if summary["ok"] else f"failed ({', '.join(summary['failures'])}{'; ' + why if why else ''})"
    left = f", {summary['later']} left for the next round" if summary["later"] else ""
    return (f"mbr connector: {head}, added {len(summary['added'])}, noted {len(summary['noted'])}, "
            f"closed {len(summary['closed'])}, wrote {len(summary['written'])}{left}")


@contextmanager
def only_one(state: Path) -> Iterator[None]:
    """Hold the lock next to the state file, so two connectors never share one memory."""
    state.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    handle = os.open(f"{state}.lock", os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Unusable(f"another connector already runs on {state}") from None
        yield
    finally:
        os.close(handle)


@contextmanager
def stop_on_signals(stop: threading.Event) -> Iterator[None]:
    """Let a request to stop end the wait between rounds. A round that is under way finishes first."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    before = {number: signal.signal(number, lambda *_: stop.set()) for number in (signal.SIGTERM, signal.SIGINT)}
    try:
        yield
    finally:
        for number, handler in before.items():
            signal.signal(number, handler)


def connect(path: Path, once: bool = False, dry_run: bool = False, wait: Callable[[float], bool] | None = None,
            out=None, err=None) -> int:
    """Run the connector from its settings file. `wait` waits between rounds and returns true to stop.

    Settings, a credential file or a state file that cannot be used raise Unusable before anything is asked.
    After that a failed round never ends the loop. `once` runs one round and returns 0 when it worked."""
    out, err = out or sys.stdout, err or sys.stderr
    settings = load_settings(path)
    read_token(settings.token_file)
    if dry_run:
        would = Connector(settings).dry()
        print(json.dumps(would, indent=2), file=out)
        return 1 if would["failures"] else 0
    stop = threading.Event()
    with only_one(settings.state), stop_on_signals(stop):
        connector = Connector(settings)
        while True:
            summary = connector.round()
            print(line(summary, connector.why), file=err, flush=True)
            if once:
                return 0 if summary["ok"] else 1
            if (wait or stop.wait)(settings.poll_seconds):
                return 0
