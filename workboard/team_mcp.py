"""Stdio Model Context Protocol (MCP) server for `workboard team`.

Lets interactive coding agents on a laptop or workstation check what an
operational team on a remote or local board is doing (`pulse`, `history`),
announce what is actively being worked on or coming soon (`working`), and
notify or collaborate with the team (`heard`, `note`, `add`, `answered`).
Standard library only.
"""
from __future__ import annotations

import json
import os
import socket
import sys
from typing import BinaryIO

from . import __version__, team
from .refused import Refused

SUPPORTED_PROTOCOLS = ("2024-11-05", "2025-03-26", "2025-06-18")

TOOLS: list[dict[str, object]] = [
    {
        "name": "ops_team_pulse",
        "description": (
            "Read the live status of the operational team board: active development/upcoming deploys (`active_work`), "
            "open incidents, customer support cases, four-eyes findings, standing duties/gaps, open questions waiting "
            "on the owner, recent owner feedback/replies, colleagues' health, and recent posts/briefings."
        ),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "ops_team_item_history",
        "description": "Read the full timeline, four-eyes finding details, questions, and posts for one board item.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "item": {"type": "integer", "description": "Board item number (e.g. 12)."},
                "before": {"type": "integer", "description": "Optional log entry ID cursor for older history pages."},
            },
            "required": ["item"],
            "additionalProperties": False,
        },
    },
    {
        "name": "ops_team_announce_work",
        "description": (
            "Tell the operational team what is actively being worked on, staged, or just landed from this machine "
            "so Fix avoids overlapping file paths, Watch/Guest know what upcoming changes to verify, and Care knows "
            "when a repair is in flight. Set status='done' to clear an entry."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "key": {"type": "string", "description": "Short slug for this work stream (e.g. 'vision-card-fix' or 'release-v0.98')."},
                "summary": {"type": "string", "description": "Plain summary of what is changing or coming (no customer PII, max 300 chars)."},
                "status": {
                    "type": "string",
                    "enum": list(team.WORK_STATUSES),
                    "description": "'working' (in progress), 'staged' (on main/staging, coming soon), 'landed' (deployed live), or 'done' (clear).",
                },
                "branch": {"type": "string", "description": "Optional git branch or tag name."},
                "paths": {"type": "string", "description": "Optional comma-separated repo paths being touched."},
                "item": {"type": "integer", "description": "Optional linked team-board item number."},
                "eta": {"type": "string", "description": "Optional timing note (e.g. 'staging ~19:30')."},
                "host": {"type": "string", "description": "Optional host label (defaults to this machine's hostname)."},
                "hours": {"type": "number", "description": "Optional hours until auto-expiry (default 6h working/staged, 12h landed)."},
            },
            "required": ["key"],
            "additionalProperties": False,
        },
    },
    {
        "name": "ops_team_notify",
        "description": (
            "Send a message, instruction, or heads-up from the owner to the operational team (or to one named member "
            "such as watch, care, growth, fix, shop, guard, or guest). Wakes the addressed member to pick it up and reply."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Message or instruction for the team."},
                "asked": {"type": "string", "description": "Optional member name to address (watch, care, growth, fix, shop, guard, guest)."},
                "about": {"type": "string", "description": "Optional subject reference such as 'item 4'."},
            },
            "required": ["text"],
            "additionalProperties": False,
        },
    },
    {
        "name": "ops_team_note",
        "description": "Add a technical note onto an open board item without changing its owner or lease.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "item": {"type": "integer", "description": "Open board item number."},
                "text": {"type": "string", "description": "Note text to record on the item timeline."},
            },
            "required": ["item", "text"],
            "additionalProperties": False,
        },
    },
    {
        "name": "ops_team_add_item",
        "description": "Create a new operational work item on the team board and optionally offer it to a member.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["incident", "support", "growth", "fix", "chore", "gap"]},
                "title": {"type": "string", "description": "Short item title (max 200 chars)."},
                "details": {"type": "string", "description": "Optional context or verification steps."},
                "to": {"type": "string", "description": "Optional member to offer the item to (e.g. 'guest', 'watch', 'fix')."},
                "next": {"type": "string", "description": "Optional suggested next step."},
                "ref": {"type": "string", "description": "Optional deduplication reference."},
            },
            "required": ["kind", "title"],
            "additionalProperties": False,
        },
    },
    {
        "name": "ops_team_answer_question",
        "description": "Answer an open multiple-choice question that a team member asked the owner.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "question": {"type": "integer", "description": "Question ID from `open_questions` in `ops_team_pulse`."},
                "choice": {"type": "integer", "description": "1-based option index chosen (1 to 4)."},
            },
            "required": ["question", "choice"],
            "additionalProperties": False,
        },
    },
]


def call_tool(name: str, arguments: dict[str, object], socket_path: str | None = None) -> dict[str, object]:
    args = {k: v for k, v in (arguments or {}).items() if v is not None}
    try:
        if name == "ops_team_pulse":
            data = team.request("pulse", {}, socket_path)
        elif name == "ops_team_item_history":
            data = team.request("history", args, socket_path)
        elif name == "ops_team_announce_work":
            if "host" not in args and args.get("status", "working") != "done":
                args["host"] = socket.gethostname()
            data = team.request("working", args, socket_path)
        elif name == "ops_team_notify":
            data = team.request("heard", args, socket_path)
        elif name == "ops_team_note":
            data = team.request("note", args, socket_path)
        elif name == "ops_team_add_item":
            data = team.request("add", args, socket_path)
        elif name == "ops_team_answer_question":
            data = team.request("answered", args, socket_path)
        else:
            return {"content": [{"type": "text", "text": f"Unknown tool: {name}"}], "isError": True}
    except (Refused, ValueError, TypeError, OSError) as exc:
        return {"content": [{"type": "text", "text": f"Refused: {exc}"}], "isError": True}
    return {"content": [{"type": "text", "text": json.dumps(data, indent=2, ensure_ascii=False)}]}


def handle_rpc(message: dict[str, object], socket_path: str | None = None) -> dict[str, object] | None:
    method = str(message.get("method") or "")
    has_id = "id" in message
    req_id = message.get("id")
    params = message.get("params") if isinstance(message.get("params"), dict) else {}

    if not has_id:
        return None
    if method == "initialize":
        requested = str(params.get("protocolVersion") or "")
        version = requested if requested in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[0]
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": version,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "workboard-team", "version": __version__},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        tool_name = str(params.get("name") or "")
        tool_args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        return {"jsonrpc": "2.0", "id": req_id, "result": call_tool(tool_name, tool_args, socket_path)}
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def _read_message(stream: BinaryIO) -> tuple[dict[str, object] | None, str]:
    while True:
        first = stream.readline()
        if not first:
            return None, "line"
        stripped = first.strip()
        if not stripped:
            continue
        if stripped.lower().startswith(b"content-length:"):
            length = int(stripped.split(b":", 1)[1].strip())
            while True:
                hdr = stream.readline()
                if not hdr or not hdr.strip():
                    break
            body = stream.read(length)
            if not body:
                return None, "header"
            return json.loads(body.decode("utf-8")), "header"
        return json.loads(stripped.decode("utf-8")), "line"


def _write_message(stream: BinaryIO, payload: dict[str, object], mode: str) -> None:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if mode == "header":
        stream.write(f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii") + raw)
    else:
        stream.write(raw + b"\n")
    stream.flush()


def serve_stdio(socket_path: str | None = None,
                in_stream: BinaryIO | None = None,
                out_stream: BinaryIO | None = None) -> int:
    path = socket_path or os.environ.get(team.SOCKET_ENV)
    inp = in_stream or sys.stdin.buffer
    out = out_stream or sys.stdout.buffer
    while True:
        try:
            msg, mode = _read_message(inp)
        except ValueError as exc:
            _write_message(out, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}}, "line")
            continue
        if msg is None:
            return 0
        if isinstance(msg, dict):
            reply = handle_rpc(msg, path)
            if reply is not None:
                _write_message(out, reply, mode)
