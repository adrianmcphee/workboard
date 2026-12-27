"""A stand-in for the `mbr` command-line tool, for tests. Standard library only, and no clock: it is deterministic.

It serves the shapes the real tool returns with `--json` from a world file, which it also changes: a note that is
written is added to its case and raises the case's revision. The world's `signals` hold, for an incident's
identifier, the alerts that `incidents show` gives as its evidence. Every invocation is appended to `calls.jsonl` next to
the world file, with its argument list, the NAMES of its environment variables and what it found in `--input-file`.

The world's `faults` tell it to misbehave:
  unauthorized: true                         every call is answered as an invalid token is
  fail: {"call": "incidents list", "page": 2, "stderr": "..."}   that page fails, with that text and exit 1
  garbage: "cases list"                      that call prints something that is not JSON and exits 0
  refuse: {"call": "operations propose", "code": "precondition_failed", "times": 1}   that call is refused with
                                             that code, always or that many times
  unsupported: "incidents"                   that group of commands says its extension is not there
  lose: "operations propose"                 the write is done, and the answer is lost (an uncertain outcome)
  hang: "operations propose"                 the write is done, and the call never returns (the caller times out)
  stuck: true                                an accepted operation is never carried out
  fail_effect: true                          an accepted operation fails when it is carried out
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import stat
import sys

VALUES = ("--workspace", "--limit", "--after", "--offset", "--environment", "--status", "--level", "--input-file",
          "--input-json", "--timeout", "--thread-limit", "--attachment-limit", "--url", "--token", "--revision",
          "--expires-at", "--body", "--assignee", "--priority")
ACTOR = "0f000000-0000-7000-8000-00000000a6e1"  # made up, as every identifier here
TIMED_OUT = {"error": {"code": "deadline_exceeded",
                       "message": "The request timed out; read the durable operation status before retrying"}}
STALE = "Operation state, approval or resource preconditions are no longer valid"


def quiet(*_: object) -> None:
    os._exit(0)


def parse(argv: list[str]) -> tuple[dict[str, str], list[str]]:
    flags: dict[str, str] = {}
    words: list[str] = []
    rest = iter(argv)
    for word in rest:
        if word in VALUES:
            flags[word] = next(rest, "")
        elif word.startswith("--"):
            flags[word] = "yes"
        else:
            words.append(word)
    return flags, words


class Exit(Exception):
    def __init__(self, code: int, out: object = None, err: object = None):
        self.code, self.out, self.err = code, out, err


def refused(call: str, code: str, message: str, status: int) -> Exit:
    """A failure, said the way the real tool says it for that group of commands."""
    group = call.split()[0]
    if group == "operations":
        return Exit(1, err={"error": {"code": code, "message": message}})
    if group == "cases":
        return Exit(1, err=f"graphql request failed: status {status}: {{\"error\":\"{message}\"}}")
    return Exit(1, err=f"incident API: HTTP {status} {code}")


def operation(world: dict, op: dict) -> dict:
    return {"id": op["id"], "workspace_id": world["workspace"], "actor_id": ACTOR,
            "capability": op["capability"], "state": op["state"], "terminal": op["state"] in ("succeeded", "failed", "canceled"),
            "revision": str(op["revision"]), "input": op["input"], "idempotency_key": op["key"],
            "revisions": op["revisions"], "requires_approval": op["capability"] == "case.resolve",
            **({"reason": op["reason"]} if op.get("reason") else {})}


def carry_out(world: dict, op: dict) -> None:
    """What the real platform's worker does with an accepted note: write it if the case has not changed since."""
    case = next(c for c in world["cases"] if c["id"] == op["input"]["case_id"])
    expected = op["revisions"][0]["revision"]
    if world["faults"].get("fail_effect") or str(case["revision"]) != expected:
        op.update(state="failed", reason="case revision conflict", revision=op["revision"] + 1)
        return
    case.setdefault("notes", []).append(op["input"]["body"])
    case["revision"] += 1
    op.update(state="succeeded", revision=op["revision"] + 1)


def read_input(call: str, flags: dict[str, str], record: dict) -> None:
    """The input file is read, and recorded, before anything is asked, as the real tool does."""
    if call not in ("operations prepare", "operations propose"):
        return
    if "--input-json" in flags or "--input-file" not in flags:
        raise Exit(2, err="this stand-in wants --input-file")
    path = Path(flags["--input-file"])
    record["input"] = {"mode": oct(stat.S_IMODE(path.stat().st_mode)), "path": str(path), "body": json.loads(path.read_text())}


def admitted(world: dict, call: str, group: str, flags: dict[str, str]) -> str:
    """The workspace of a call that may be answered. Credentials, the faults that stop a call, and `--json`."""
    faults = world["faults"]
    if os.environ.get("MBR_TOKEN") is None or not os.environ.get("MBR_URL"):
        raise Exit(2, err="missing credentials: pass --token, set MBR_TOKEN, or run mbr auth login")
    workspace = flags.get("--workspace") or (os.environ.get("MBR_WORKSPACE_ID") if group in ("incidents", "issues") else "")
    if not workspace:
        raise Exit(2, err="--workspace is required")
    if faults.get("unauthorized") or os.environ["MBR_TOKEN"] != world["token"] or workspace != world["workspace"]:
        raise refused(call, "unauthenticated", "Authentication is required", 401)
    if faults.get("unsupported") == group:
        raise Exit(1, err=f"{group}/v1 is unavailable; install and activate a compatible extension")
    if faults.get("garbage") == call:
        raise Exit(0, out="<html>not what was asked for</html>")
    refuse = faults.get("refuse") or {}
    if refuse.get("call") == call:
        if "times" in refuse:  # refuse that many times, then answer again
            refuse["times"] -= 1
            if refuse["times"] <= 0:
                del faults["refuse"]
        raise refused(call, refuse["code"], "refused by the test", 409)
    if "--json" not in flags:
        raise Exit(2, err="this stand-in only speaks --json")
    return workspace


def listed(world: dict, call: str, group: str, flags: dict[str, str], workspace: str) -> dict:
    """One page of a list, in the shape of its group."""
    items = world[group]
    for flag, field in (("--environment", "environment"), ("--status", "status"), ("--level", "level")):
        if flag in flags:
            items = [i for i in items if i[field] == flags[flag]]
    after = flags.get("--after") or flags.get("--offset") or "0"
    start = int(after[1:]) if after.startswith("p") else int(after) if after.isdigit() else \
        next(n for n, i in enumerate(items, 1) if i["id"] == after)
    size = max(1, min(int(world.get("page", 2)), int(flags.get("--limit", "20"))))
    some, more = items[start:start + size], (start + size if start + size < len(items) else None)
    fail = world["faults"].get("fail") or {}
    if fail.get("call") == call and fail.get("page", 1) == start // size + 1:
        raise Exit(1, err=fail.get("stderr", "instance unavailable: check reachability, TLS, runtime health and credential scope"))
    public = [{k: v for k, v in i.items() if k != "notes"} for i in some]
    if group == "incidents":
        return {"contract": "operational-health/v1", "workspaceId": workspace,
                "incidents": {"items": public, **({"next": f"p{more}"} if more is not None else {})}}
    if group == "issues":
        return {"contract": "error-tracking/v1", "workspaceId": workspace, "filters": {"environment": "", "release": ""},
                "issues": {"items": public, **({"nextOffset": more} if more is not None else {})}}
    cases = [{k: v for k, v in c.items() if k != "revision"} for c in public]
    return {"cases": cases, "pageInfo": {"hasNextPage": more is not None, "endCursor": cases[-1]["id"] if cases else None},
            "totalCount": len(items)}


def shown(world: dict, call: str, group: str, words: list[str], workspace: str) -> dict:
    """One record, in the shape of its group."""
    found = next((i for i in world[group] if len(words) > 2 and i["id"] == words[2]), None)
    if not found:
        raise refused(call, "not_found", "not found", 404)
    if group == "incidents":
        return {"contract": "operational-health/v1", "workspaceId": workspace, "incident": found,
                "evidence": {"signals": {"items": world.get("signals", {}).get(found["id"], [])}, "projections": {"items": []}}}
    if group == "issues":
        return {"contract": "error-tracking/v1", "workspaceId": workspace,
                "evidence": {"issue": found, "latestEvent": {"exceptions": [{"type": "Boom", "value": "kaboom", "frames": []}]}}}
    empty = {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}}
    return {**{k: v for k, v in found.items() if k not in ("notes", "revision", "category")},
            "workThreadPage": empty, "attachmentPage": empty}


def proposed(world: dict, call: str, action: str, record: dict, workspace: str) -> dict:
    """`operations prepare` and `operations propose`: revisions, idempotency by capability and key, and the faults
    that lose or hold back the answer after the write was accepted."""
    body, faults = record["input"]["body"], world["faults"]
    capability, given = body.get("capability"), body.get("input") or {}
    if capability not in ("case.note", "case.resolve") or not isinstance(given, dict):
        raise refused(call, "invalid_request", "Operation input or request parameters are invalid", 400)
    case = next((c for c in world["cases"] if c["id"] == given.get("case_id")), None)
    if not case:
        raise refused(call, "not_found", "Operation or receipt cursor was not found", 404)
    current = [{"resource": f"work.case/{case['id']}", "revision": str(case["revision"])}]
    resolved = capability == "case.resolve" and case["status"] in ("resolved", "closed")
    if action == "prepare":
        if resolved:
            raise refused(call, "precondition_failed", STALE, 412)
        return {"workspace_id": workspace, "actor_id": ACTOR, "capability": capability, "input": given, "input_hash": "0" * 64,
                "encoding_version": "mbr-json-v1", "revisions": current, "requires_approval": capability == "case.resolve"}
    key = f"{capability} {body.get('idempotency_key')}"
    op = world["operations"].get(key)
    if op and (op["input"] != given or op["revisions"] != body.get("revisions")):
        raise refused(call, "conflict", "Operation revision or idempotency precondition changed", 409)
    if not op:
        if body.get("revisions") != current or resolved:
            raise refused(call, "precondition_failed", STALE, 412)
        op = {"id": f"0f000000-0000-7000-8000-{len(world['operations']) + 1:012d}", "capability": capability, "input": given,
              "key": body["idempotency_key"], "revisions": body["revisions"], "revision": 1,
              "state": "awaiting_approval" if capability == "case.resolve" else "accepted"}
        world["operations"][key] = op
    if faults.get("lose") == call:
        raise Exit(1, err=TIMED_OUT)
    if faults.get("hang") == call:
        record["hung"] = True
        raise Exit(-1)
    return operation(world, op)


def waited(world: dict, call: str, words: list[str]) -> Exit:
    """`operations wait`: an accepted note is carried out here, unless the world says it is stuck."""
    op = next((o for o in world["operations"].values() if len(words) > 2 and o["id"] == words[2]), None)
    if not op:
        raise refused(call, "not_found", "Operation or receipt cursor was not found", 404)
    if op["state"] == "accepted" and not world["faults"].get("stuck"):
        carry_out(world, op)
    if op["state"] not in ("succeeded", "failed", "canceled"):
        raise Exit(1, err=TIMED_OUT)
    return Exit(0 if op["state"] == "succeeded" else 1, out={"operation": operation(world, op), "receipts": []})


def answer(world: dict, flags: dict[str, str], words: list[str], record: dict) -> object:
    call = " ".join(words[:2])
    group, action = (words + ["", ""])[:2]
    read_input(call, flags, record)
    workspace = admitted(world, call, group, flags)
    if call in ("incidents list", "cases list", "issues list"):
        return listed(world, call, group, flags, workspace)
    if call in ("incidents show", "cases show", "issues show"):
        return shown(world, call, group, words, workspace)
    if call in ("operations prepare", "operations propose"):
        return proposed(world, call, action, record, workspace)
    if call == "operations wait":
        raise waited(world, call, words)
    raise Exit(2, err=f"this stand-in does not know {call!r}; the connector must never run it")


def main(world_path: str, argv: list[str]) -> int:
    signal.signal(signal.SIGTERM, quiet)
    signal.signal(signal.SIGQUIT, quiet)
    path = Path(world_path)
    world = json.loads(path.read_text())
    world.setdefault("faults", {})
    world.setdefault("operations", {})
    flags, words = parse(argv)
    record: dict = {"argv": argv, "env": sorted(os.environ)}
    try:
        done = Exit(0, out=answer(world, flags, words, record))
    except Exit as exit_:
        done = exit_
    path.write_text(json.dumps(world, indent=1))
    with path.with_name("calls.jsonl").open("a") as calls:
        calls.write(json.dumps(record) + "\n")
    if done.code == -1:  # never answer: the caller's timeout ends this
        signal.pause()
    if done.out is not None:
        print(done.out if isinstance(done.out, str) else json.dumps(done.out, indent=2))
    if done.err is not None:
        print(done.err if isinstance(done.err, str) else json.dumps(done.err, indent=2), file=sys.stderr)
    return done.code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2:]))
