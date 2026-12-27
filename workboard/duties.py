"""Standing duties of a team: who looks after what, who stands in, and what happens when nobody does.

An item is one piece of work and ends. A duty comes back: somebody looks at it at least every so many hours and
says what they saw. Every duty has an owner and a stand-in, so it survives one member that is away. A duty nobody
did, or that its owner cannot do, becomes an item of kind `gap` that the team has to solve: one of them takes it
over, proposes a better division, or asks the person. The team may add and move duties, always with the yes of a
second member, and never drops one: only the person does.

The board also keeps attendance. A member whose program cannot run says nothing by itself, so the board says it.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time

from . import store
from .refused import Refused

SCHEMA = """
CREATE TABLE IF NOT EXISTS duties (
  id INTEGER PRIMARY KEY, key TEXT UNIQUE, title TEXT NOT NULL, what TEXT NOT NULL, owner TEXT NOT NULL,
  standin TEXT NOT NULL, hours REAL NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('proposed','active','declined','replaced','dropped')),
  proposed_by TEXT, why TEXT NOT NULL DEFAULT '', replaces INTEGER REFERENCES duties(id), seed TEXT,
  created_at REAL NOT NULL, active_at REAL, last_at REAL, last_by TEXT, last_saw TEXT);
CREATE TABLE IF NOT EXISTS attendance (
  member TEXT PRIMARY KEY, first_run REAL, last_run REAL, last_call REAL, failing_since REAL, trouble TEXT);
"""
OWN_REFS = ("duty:", "member:")  # what the board's own items are about; nobody else writes these refs
KEY = re.compile(r"[a-z][a-z0-9-]{1,39}")
FIELDS = ("key", "title", "what", "owner", "standin", "hours")
LONGEST_H = 31 * 24
BOARD = "board"  # how the log and an item name the board itself; no account can be called this


def _hours(value: object) -> float:
    try:
        hours = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise Refused("hours= is a number: how long the duty may go without anybody looking") from None
    if not 1 <= hours <= LONGEST_H:
        raise Refused(f"hours= is between 1 and {LONGEST_H}")
    return hours


def _pair(owner: object, standin: object, members: list[str]) -> None:
    for name, role in ((owner, "owner"), (standin, "stand-in")):
        if name not in members:
            raise Refused(f"the {role} is one of {', '.join(members)}")
    if owner == standin:
        raise Refused("the stand-in is another member than the owner")


def declared(entries: list[dict], members: list[str]) -> list[dict]:
    """The duties in the settings, checked. Each has a key that never changes, so the board knows it again."""
    keys: set[str] = set()
    for entry in entries:
        key = str(entry.get("key", ""))
        if not KEY.fullmatch(key) or key in keys:
            raise Refused(f"every duty has a key of its own, a short word such as site-works; not {key!r}")
        keys.add(key)
        if set(entry) != set(FIELDS):
            raise Refused(f"duty {key} has exactly {', '.join(FIELDS)}")
        try:
            _pair(entry["owner"], entry["standin"], members)
            _hours(entry["hours"])
        except Refused as refused:
            raise Refused(f"duty {key}: {refused}") from None
        if not str(entry["title"]).strip() or not str(entry["what"]).strip():
            raise Refused(f"duty {key} needs a title and what to look at")
    return entries


class Duties:
    """The part of the board about duties and attendance. `Team` brings the database, the clock and the log."""

    def _set_duties(self, settings: dict) -> None:
        self.standin_s = float(settings.get("standin_hours", 3)) * 3600
        self.stuck_s = float(settings.get("stuck_minutes", 60)) * 60
        self.silent_s = float(settings.get("silent_minutes", 30)) * 60
        self.started = self.clock()
        wanted = declared(settings.get("duties", []), self.checkers)
        for entry in wanted:
            self._declare(entry)
        keys = [entry["key"] for entry in wanted]
        for row in self.db.execute("SELECT * FROM duties WHERE state='active' AND key IS NOT NULL").fetchall():
            if row["key"] not in keys:
                self._drop(row, "it is no longer in the settings")
                self.db.execute("UPDATE duties SET seed=NULL WHERE id=?", (row["id"],))  # put back in the settings, it counts again

    def _declare(self, entry: dict) -> None:
        """Put a duty from the settings on the board, once. A duty the team moved since stays moved until its entry changes."""
        seed = hashlib.sha256(json.dumps([entry[f] for f in FIELDS]).encode()).hexdigest()
        known = self.db.execute("SELECT * FROM duties WHERE key=?", (entry["key"],)).fetchone()
        if known and known["seed"] == seed:
            return
        values = (entry["title"].strip(), entry["what"].strip(), entry["owner"], entry["standin"], float(entry["hours"]), seed)
        if known:
            self.db.execute("""UPDATE duties SET title=?, what=?, owner=?, standin=?, hours=?, seed=?,
                               active_at=CASE state WHEN 'active' THEN active_at ELSE ? END, state='active' WHERE id=?""",
                            (*values, self.clock(), known["id"]))
            id_ = known["id"]
        else:
            now = self.clock()
            id_ = self.db.execute("""INSERT INTO duties (title,what,owner,standin,hours,seed,key,state,created_at,active_at)
                                     VALUES (?,?,?,?,?,?,?,'active',?,?)""", (*values, entry["key"], now, now)).lastrowid
        self._log(BOARD, "duty", f"duty {id_}", f"{entry['title']}: {entry['owner']}, stand-in {entry['standin']}")

    # -- reading

    def _awake(self) -> float:
        """Since when the team could have worked: the board's last start, or the end of the last pause."""
        return max(self.started, float(store.get_meta(self.db, "resumed_at") or 0))

    @staticmethod
    def _due_at(row: sqlite3.Row) -> float:
        return row["last_at"] + row["hours"] * 3600 if row["last_at"] else row["active_at"]

    def _open_for(self, ref: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM items WHERE ref=? AND state!='done'", (ref,)).fetchone()

    def _active(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM duties WHERE state='active' ORDER BY id").fetchall()

    def _attended(self, who: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM attendance WHERE member=? AND first_run IS NOT NULL", (who,)).fetchone()

    def _status(self, row: sqlite3.Row, now: float) -> str:
        gap = self._open_for(f"duty:{row['id']}")
        if gap:
            return f"a gap, see item {gap['id']}"
        return "due" if now >= self._due_at(row) else "looked after"

    def _duty_list(self, now: float) -> list[dict]:
        return [{"id": r["id"], "title": r["title"], "owner": r["owner"], "standin": r["standin"], "hours": r["hours"],
                 "last_by": r["last_by"], "hours_ago": round((now - r["last_at"]) / 3600, 1) if r["last_at"] else None,
                 "last_saw": r["last_saw"], "due": self._clock_text(self._due_at(r)), "status": self._status(r, now)}
                for r in self._active()]

    def _colleagues(self, now: float) -> dict[str, str]:
        """What the board knows of each member that runs a program: at work, not started yet, or unable to work."""
        found = {}
        for name in self.checkers:
            row = self.db.execute("SELECT * FROM attendance WHERE member=?", (name,)).fetchone()
            if row and row["failing_since"]:
                found[name] = f"cannot work since {self._clock_text(row['failing_since'])}: {row['trouble']}"
            elif not row or not row["first_run"]:
                found[name] = "has not started yet"
            elif self._open_for(f"member:{name}"):
                found[name] = f"has not been heard from since {self._clock_text(row['last_call'])}"
            else:
                found[name] = f"last finished a run at {self._clock_text(row['last_run'])}"
        return found

    @staticmethod
    def _clock_text(at: float) -> str:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(at))

    def _duties_due(self, who: str, now: float) -> list[dict]:
        """The duties `who` has to do now: their own, and one they stand in for when its owner did not or cannot."""
        due = []
        for row in self._active():
            since = self._due_at(row)
            if who not in (row["owner"], row["standin"]) or now < since or self._open_for(f"duty:{row['id']}"):
                continue
            late = now - max(since, self._awake())
            if who == row["standin"] and late < self.standin_s and not self._open_for(f"member:{row['owner']}"):
                continue
            due.append({"id": row["id"], "title": row["title"], "what": row["what"], "last_saw": row["last_saw"],
                        "next": f"due since {self._clock_text(since)}",
                        **({"you_stand_in_for": row["owner"]} if who == row["standin"] else {})})
        return due

    def _decides(self, row: sqlite3.Row) -> str:
        """Whose yes a proposed duty needs: its owner's, or its stand-in's when the owner proposed it."""
        return row["standin"] if row["owner"] == row["proposed_by"] else row["owner"]

    def _to_accept(self, who: str, now: float) -> list[dict]:
        rows = self.db.execute("SELECT * FROM duties WHERE state='proposed' ORDER BY id").fetchall()
        return [{k: r[k] for k in ("id", "title", "what", "owner", "standin", "hours", "why", "proposed_by", "replaces")}
                for r in rows if who != r["proposed_by"] and who in self.checkers
                and (who == self._decides(r) or now - r["created_at"] >= self.unowned_s)]

    # -- doing a duty, or saying that you cannot

    def _duty(self, id_: object, state: str = "active") -> sqlite3.Row:
        row = self._row("duties", id_)
        if row["state"] != state:
            raise Refused(f"duty {id_} is {row['state']}, not {state}")
        return row

    def do_did(self, who, duty, saw):
        """Somebody looked. What they saw stays on the board until the next time."""
        row, saw = self._duty(duty), self._text(saw, "what you saw (saw=)", 500)
        gap = self._open_for(f"duty:{row['id']}")
        if who not in (row["owner"], row["standin"]) and not (gap and gap["owner"] == who):
            raise Refused(f"duty {duty} belongs to {row['owner']}, and {row['standin']} stands in; take its gap item first, or propose a change")
        self.db.execute("UPDATE duties SET last_at=?, last_by=?, last_saw=? WHERE id=?", (self.clock(), who, saw, row["id"]))
        self._log(who, "did", f"duty {row['id']}", saw)
        if gap and gap["owner"] in (None, who):
            self._close(gap, who, f"done again: {saw}")
        return {"duty": row["id"]}

    def do_cannot(self, who, duty, because):
        """The owner or the stand-in cannot do it: no access, no tool, or it asks for something nobody has. That is a gap."""
        row, because = self._duty(duty), self._text(because, "why you cannot (because=)", 500)
        if who not in (row["owner"], row["standin"]):
            raise Refused(f"duty {duty} belongs to {row['owner']}, and {row['standin']} stands in")
        other = row["standin"] if who == row["owner"] else row["owner"]
        gap = self._open_for(f"duty:{row['id']}")
        if gap:  # the other one had it first: now it is everybody's
            self._change(gap["id"], details=f"{gap['details']}\n{who.capitalize()} cannot do it either: {because}", next=self._steps(row, nobody=True),
                         **({"offered_to": None} if gap["offered_to"] == who else {}))
            self._log(who, "cannot", f"item {gap['id']}", because)
            return {"item": gap["id"]}
        return {"item": self._raise("gap", f"{who.capitalize()} cannot do: {row['title']}", f"{because}\nWhat to look at: {row['what']}",
                                    f"duty:{row['id']}", other, who, self._steps(row))}

    @staticmethod
    def _steps(row: sqlite3.Row, nobody: bool = False) -> str:
        """What closes a gap, in the words of the command: whoever gets the item has not seen how the duty works."""
        look = f'did duty={row["id"]} saw="..."'
        if nobody:
            return (f"Whoever can: take this item, look, then {look}. Then settle who does it from now on: propose ... replaces={row['id']}. "
                    "When none of you can, ask for what is missing.")
        return f'Look yourself, then {look}, which closes this. When you cannot either: cannot duty={row["id"]} because="..."'

    # -- changing who does what

    def do_propose(self, who, title, what, owner, standin, hours, why, replaces=None):
        """A duty nobody has yet, or another division of one there is. It counts from the yes of a second member."""
        if who not in self.checkers:
            raise Refused(f"duties are for {', '.join(self.checkers)}")
        _pair(owner, standin, self.checkers)
        title, why = self._public(title, "the title", 120), self._public(why, "why it is needed (why=)", 200)
        what, hours = self._text(what, "what to look at (what=)", 1000), _hours(hours)
        old = self._duty(replaces) if replaces else None
        for row in self.db.execute("SELECT * FROM duties WHERE state IN ('active','proposed')"):
            if row["title"].casefold() == title.casefold() and (not old or row["id"] != old["id"]):
                raise Refused(f"duty {row['id']} already says that ({row['owner']}, stand-in {row['standin']}); change it with replaces={row['id']}")
            if old and row["state"] == "proposed" and row["replaces"] == old["id"]:
                raise Refused(f"duty {row['id']} already proposes a change of duty {old['id']}")
        id_ = self.db.execute("""INSERT INTO duties (title,what,owner,standin,hours,state,proposed_by,why,replaces,created_at)
                                 VALUES (?,?,?,?,?,'proposed',?,?,?,?)""",
                              (title, what, owner, standin, hours, who, why, old["id"] if old else None, self.clock())).lastrowid
        self._log(who, "propose", f"duty {id_}", f"{title}: {owner}, stand-in {standin}. {why}")
        return {"duty": id_, "waits_for": self._decides(self._row("duties", id_))}

    def _answering(self, who: str, duty: object) -> sqlite3.Row:
        row = self._duty(duty, "proposed")
        if who not in self.checkers or who == row["proposed_by"]:
            raise Refused(f"duty {duty} waits for {self._decides(row)}: another member than the one who proposed it")
        if who != self._decides(row) and self.clock() - row["created_at"] < self.unowned_s:
            raise Refused(f"duty {duty} waits for {self._decides(row)}")
        return row

    def do_accept(self, who, duty):
        """The second member says yes, and from now on it counts. Somebody who answers for an absent colleague gets the part."""
        row = self._answering(who, duty)
        owner, standin = row["owner"], row["standin"]
        if who != self._decides(row):
            owner, standin = (owner, who) if owner == row["proposed_by"] else (who, standin if standin != who else row["proposed_by"])
        old = self._row("duties", row["replaces"]) if row["replaces"] else None
        if old and old["state"] == "active":
            self.db.execute("UPDATE duties SET state='replaced', key=NULL, seed=NULL WHERE id=?", (old["id"],))
            self.db.execute("UPDATE duties SET key=?, seed=?, last_at=?, last_by=?, last_saw=? WHERE id=?",
                            (old["key"], old["seed"], old["last_at"], old["last_by"], old["last_saw"], row["id"]))
        self.db.execute("UPDATE duties SET state='active', owner=?, standin=?, active_at=? WHERE id=?",
                        (owner, standin, self.clock(), row["id"]))
        said = f"{owner.capitalize()} now looks after \"{row['title']}\", with {standin.capitalize()} as stand-in. Why: {row['why']}"
        self._log(who, "accept", f"duty {row['id']}", said)
        self._post(who, said, f"duty {row['id']}")
        gap = self._open_for(f"duty:{old['id']}") if old else None
        if gap and gap["owner"] in (None, who, row["proposed_by"]):
            self._close(gap, who, f"duty {row['id']} replaces it: {said}")
        return {"duty": row["id"], "owner": owner, "standin": standin}

    def do_decline(self, who, duty, reason):
        row, reason = self._answering(who, duty), self._text(reason, "the reason", 300)
        self.db.execute("UPDATE duties SET state='declined' WHERE id=?", (row["id"],))
        self._log(who, "decline", f"duty {row['id']}", reason)
        return {"duty": row["id"]}

    def do_drop_duty(self, who, duty):
        """Only the person ends a duty. One from the settings comes back at the next start when its entry changed."""
        self._relay(who)
        self._drop(self._duty(duty), f"{self.person} ended it", self.person)
        return {"duty": int(duty)}

    def _drop(self, row: sqlite3.Row, reason: str, who: str = BOARD) -> None:
        self.db.execute("UPDATE duties SET state='dropped' WHERE id=?", (row["id"],))
        self._log(who, "drop duty", f"duty {row['id']}", reason)
        gap = self._open_for(f"duty:{row['id']}")
        if gap:
            self._close(gap, who, reason)

    # -- attendance

    def _called(self, who: str) -> None:
        """A member's program asked what waits. That shows it is alive, not that it can work."""
        if who not in self.checkers:
            return
        self.db.execute("""INSERT INTO attendance (member, last_call) VALUES (?,?)
                           ON CONFLICT(member) DO UPDATE SET last_call=excluded.last_call""", (who, self.clock()))
        self._back(who, "it calls again")

    def _ran(self, who: str) -> None:
        """A run ended well, so the member can work."""
        if who not in self.checkers:
            return
        now = self.clock()
        self.db.execute("""INSERT INTO attendance (member, first_run, last_run, last_call) VALUES (?,?,?,?) ON CONFLICT(member)
                           DO UPDATE SET first_run=COALESCE(first_run, excluded.first_run), last_run=excluded.last_run,
                           last_call=excluded.last_call, failing_since=NULL, trouble=NULL""", (who, now, now, now))
        store.set_meta(self.db, "nobody_can_work", "")
        self._back(who, "it finished a run")

    def _back(self, who: str, how: str) -> None:
        item = self._open_for(f"member:{who}")
        failing = self.db.execute("SELECT failing_since FROM attendance WHERE member=?", (who,)).fetchone()[0]
        if item and not failing and item["owner"] is None:
            self._close(item, BOARD, how)

    def do_failed(self, who, why):
        """The program that starts a member says that a run failed. It goes on trying; the board tells the others in time."""
        if who not in self.checkers:
            raise Refused(f"only {', '.join(self.checkers)} have runs that can fail")
        self.db.execute("""INSERT INTO attendance (member, last_call, failing_since, trouble) VALUES (?,?,?,?) ON CONFLICT(member)
                           DO UPDATE SET last_call=excluded.last_call, trouble=excluded.trouble,
                           failing_since=COALESCE(failing_since, excluded.failing_since)""",
                        (who, self.clock(), self.clock(), self._text(why, "why it failed", 200)))
        return {}

    # -- what the board does by itself

    def _raise(self, kind: str, title: str, details: str, ref: str, to: str | None, who: str = BOARD, steps: str = "") -> int:
        now = self.clock()
        id_ = self.db.execute("""INSERT INTO items (kind,title,details,ref,offered_to,next,created_by,created_at,updated_at)
                                 VALUES (?,?,?,?,?,?,?,?,?)""", (kind, title[:200], details, ref, to, steps, who, now, now)).lastrowid
        self._log(who, "add", f"item {id_}", f"{title}\n{details}")
        return id_

    def _close(self, item: sqlite3.Row, who: str, evidence: str) -> None:
        self._change(item["id"], state="done", owner=item["owner"] or (who if who in self.workers else None), offered_to=None,
                     evidence=evidence, lease_until=None)
        self._log(who, "done", f"item {item['id']}", evidence)

    def _settle_duties(self, now: float) -> None:
        """Turn what nobody did, and a member that cannot work, into work for the others. Silence while paused is no news."""
        if store.get_meta(self.db, "paused"):
            return
        self._absent(now)
        for row in self._active():
            late = now - max(self._due_at(row), self._awake())
            if late < 2 * self.standin_s or self._open_for(f"duty:{row['id']}"):
                continue
            if self._attended(row["owner"]) or self._attended(row["standin"]):  # before either ever worked, the team is still being set up
                last = f"last done {self._clock_text(row['last_at'])} by {row['last_by']}" if row["last_at"] else "never done"
                self._raise("gap", f"Nobody did: {row['title']}", f"{row['what']}\nIt is {row['owner']}'s, {row['standin']} stands in; {last}.",
                            f"duty:{row['id']}", None, steps=self._steps(row, nobody=True))

    def _absent(self, now: float) -> None:
        """One item for each time a member stops, offered to the first colleague who can work. With nobody left who
        can read an item, the board tells the person itself, once."""
        for row in self.db.execute("SELECT * FROM attendance WHERE failing_since IS NOT NULL OR first_run IS NOT NULL").fetchall():
            name = row["member"]
            if row["failing_since"]:
                since, wait, what = row["failing_since"], self.stuck_s, f"{name.capitalize()} cannot work: {row['trouble']}"
            else:
                since, wait, what = max(row["last_call"], self._awake()), self.silent_s, f"{name.capitalize()} has not been heard from"
            if name not in self.checkers or now - since < wait or self.db.execute(
                    "SELECT 1 FROM items WHERE ref=? AND (state!='done' OR created_at>=?)", (f"member:{name}", since)).fetchone():
                continue
            able = [c for c in self.checkers if c != name and self._can_work(c, now)]
            owns = [r["title"] for r in self._active() if r["owner"] == name]
            self._raise("incident", what, f"Since {self._clock_text(since)}. Its duties go to their stand-ins until it is back: "
                        + (", ".join(f'"{title}"' for title in owns) or "none") + ".", f"member:{name}", able[0] if able else None)
            if not able and not store.get_meta(self.db, "nobody_can_work"):
                store.set_meta(self.db, "nobody_can_work", "yes")
                self._post(BOARD, f"Nobody on the team can work now. {what}. Nobody looks after anything until this is solved.",
                           f"member {name}", urgent=True)

    def _can_work(self, who: str, now: float) -> bool:
        """It ran before, its last run did not fail, and its program still calls."""
        row = self._attended(who)
        return bool(row) and not row["failing_since"] and now - max(row["last_call"], self._awake()) < self.silent_s
