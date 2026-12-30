"""Owner (`person_uid`), active work announcements, SSH socket transport, and stdio MCP for `workboard team`."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import threading
import unittest

from workboard import cli, team, team_mcp
from workboard.team import Refused


class OwnerAndActiveWork(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.now = 1_800_000_000.0
        self.settings = {
            "person": "adrian",
            "person_uid": 1000,
            "members": {
                "watch": {"uid": 1, "outside": True},
                "growth": {"uid": 2},
                "fix": {"uid": 3},
                "gate": {"uid": 9, "relay": True},
                "mbr": {"uid": 20, "connector": "mbr"},
            },
        }
        self.team = team.Team(self.folder / "team.db", self.settings, clock=lambda: self.now)
        self.addCleanup(self.team.db.close)

    def do(self, who: str, verb: str, **args: object) -> dict:
        return self.team.handle(who, verb, args)

    def test_person_uid_cannot_overlap_any_member_uid(self) -> None:
        bad = {**self.settings, "person_uid": 3}
        with self.assertRaisesRegex(Refused, "share an account"):
            team.Team(self.folder / "bad.db", bad)
        cfg = self.folder / "team.toml"
        cfg.write_text('[team]\nperson = "adrian"\nperson_uid = 1\ndb = "d"\nsocket = "s"\n'
                       '[team.members]\nwatch = { uid = 1 }\nfix = { uid = 2 }\n')
        with self.assertRaisesRegex(Refused, "share an account"):
            team.load_settings(cfg)

    def test_owner_can_check_pulse_notify_team_note_and_add_work_without_breaking_four_eyes(self) -> None:
        finding = self.do("watch", "add", kind="finding", title="Menu overlaps logo on iPad",
                          details="seen on /pricing landscape", impact="cannot tap sign in")["item"]
        # Owner cannot add a finding directly or validate/confirm one (four-eyes belongs to members).
        with self.assertRaisesRegex(Refused, "a member who sees a problem"):
            self.do("adrian", "add", kind="finding", title="x", details="y", impact="z")
        for forbidden, fargs in (
            ("validate", {"item": finding, "checked": "saw it", "spec": "fix css"}),
            ("refute", {"item": finding, "reason": "fine"}),
            ("take", {"item": finding, "next": "fix"}),
            ("done", {"item": finding, "evidence": "done"}),
            ("outbox", {}),
            ("sent", {"post": 1}),
            ("outside_log", {}),
        ):
            with self.subTest(forbidden), self.assertRaises(Refused):
                self.do("adrian", forbidden, **fargs)

        # Owner can add a collaboration note, notify a member, queue a chore, and answer a question.
        self.do("adrian", "note", item=finding, text="Reproduced locally on MacBook; leave CSS header alone until growth validates")
        fb = self.do("adrian", "heard", text="Watch, please check staging error rates after the 19:00 deploy", asked="watch")["feedback"]
        chore = self.do("adrian", "add", kind="chore", title="Re-walk pricing page after deploy", to="growth")["item"]

        # Members see what Adrian said and what was offered to them.
        watch_view = self.do("watch", "start")
        self.assertEqual(watch_view["waiting_on_you"]["adrian_said"][0]["id"], fb)
        growth_view = self.do("growth", "start")
        self.assertEqual(growth_view["waiting_on_you"]["offered_to_you"][0]["id"], chore)

        # When a member asks a question, Adrian can answer directly from the pulse view without Telegram.
        self.do("growth", "take", item=chore, next="check staging URL")
        qid = self.do("growth", "ask", item=chore, question="Check Dutch or English pricing first?", options="Dutch | English")["question"]
        pulse = self.do("adrian", "pulse")
        self.assertEqual(pulse["open_questions"][0]["id"], qid)
        self.assertEqual(pulse["open_questions"][0]["options"], ["Dutch", "English"])
        self.do("adrian", "answered", question=qid, choice=1)
        self.assertEqual(self.do("adrian", "pulse")["open_questions"], [])
        chore_row = next(i for i in self.do("growth", "board")["items"] if i["id"] == chore)
        self.assertIn("adrian chose: Dutch", chore_row["next"])

    def test_active_work_lifecycle_shows_upcoming_changes_to_all_members_and_expires(self) -> None:
        item = self.do("watch", "add", kind="incident", title="Slow Vision Card reactions")["item"]
        self.do("adrian", "working", key="macbook:style-reactions",
                summary="Optimising style reaction mutation on MacBook",
                status="working", host="MacBook-Pro", branch="fix/style-reactions",
                paths="contexts/explore, platform/internal/contexts/explore",
                item=item, eta="staging ~19:30", hours=4)

        # Every member sees active_work both in start() and in news!
        fix_start = self.do("fix", "start")
        self.assertEqual(len(fix_start["active_work"]), 1)
        entry = fix_start["active_work"][0]
        self.assertEqual((entry["key"], entry["who"], entry["status"], entry["host"], entry["item"]),
                         ("macbook:style-reactions", "adrian", "working", "MacBook-Pro", item))
        self.assertTrue(any(n["action"] == "working" and "Optimising style reaction" in n["body"] for n in fix_start["news"]))

        # Status updates (staged -> landed) keep the summary and metadata without repeating them.
        self.do("adrian", "working", key="macbook:style-reactions", status="staged", eta="promoting after smoke test")
        staged = self.do("watch", "board")["active_work"][0]
        self.assertEqual((staged["status"], staged["summary"], staged["eta"]),
                         ("staged", "Optimising style reaction mutation on MacBook", "promoting after smoke test"))

        # PII in summary is refused.
        with self.assertRaisesRegex(Refused, "email address"):
            self.do("adrian", "working", key="bad", summary="Fixing account for jan@example.com")

        # Expiry removes stale entries automatically, and status='done' clears immediately.
        self.now += 7 * 3600
        self.assertEqual(self.do("watch", "board")["active_work"], [])
        self.do("adrian", "working", key="macbook:style-reactions", status="landed")
        self.assertEqual(self.do("watch", "board")["active_work"][0]["status"], "landed")
        self.do("adrian", "working", key="macbook:style-reactions", status="done")
        self.assertEqual(self.do("watch", "board")["active_work"], [])


class RemoteSocketAndMCP(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.sock = self.folder / "board.sock"
        uid = os.getuid()
        self.board = team.Team(
            self.folder / "board.db",
            {
                "person": "adrian",
                "person_uid": uid,
                "members": {
                    "watch": {"uid": uid + 1, "outside": True},
                    "fix": {"uid": uid + 2},
                    "gate": {"uid": uid + 3, "relay": True},
                },
            },
        )
        self.server = team.Server(self.board, self.sock)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05})
        self.thread.start()
        self.addCleanup(lambda: (self.server.shutdown(), self.thread.join(), self.server.server_close(), self.board.db.close()))

    def test_kernel_authenticates_person_uid_and_ssh_transport_passes_json_over_stdin(self) -> None:
        # Mock `ssh` binary that runs `python3 -m workboard team --socket <local_sock> raw` with stdin preserved.
        bin_dir = self.folder / "bin"
        bin_dir.mkdir()
        fake_ssh = bin_dir / "ssh"
        repo_root = Path(__file__).resolve().parents[1]
        fake_ssh.write_text(
            f"#!/bin/sh\n"
            f"PYTHONPATH={repo_root} exec {sys.executable} -m workboard team --socket {self.sock} raw\n",
            encoding="utf-8",
        )
        fake_ssh.chmod(stat.S_IRWXU)

        old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = f"{bin_dir}:{old_path}"
        self.addCleanup(os.environ.__setitem__, "PATH", old_path)

        ssh_url = f"ssh://adrian@launch{self.sock}"
        tricky = 'Deploying v0.98; check quotes "a" \'b\' $PATH `uname` and\nsecond line'
        res = team.request("heard", {"text": tricky, "asked": "watch"}, ssh_url)
        self.assertEqual(res, {"feedback": 1})
        pulse = team.request("pulse", {}, ssh_url)
        self.assertEqual(pulse["recent_feedback"][0]["text"], tricky)

        # CLI `pulse` human output and `say` alias work against the socket.
        buf = io.StringIO()
        orig_stdout = sys.stdout
        sys.stdout = buf
        try:
            rc_say = cli.main(["team", "--socket", ssh_url, "say", "text=Heads up team", "asked=fix"])
            rc_work = cli.main(["team", "--socket", ssh_url, "working", "key=mac:explore", "summary=Working on explore UX"])
            rc_pulse = cli.main(["team", "--socket", ssh_url, "pulse"])
        finally:
            sys.stdout = orig_stdout
        self.assertEqual((rc_say, rc_work, rc_pulse), (0, 0, 0))
        rendered = buf.getvalue()
        self.assertIn("Active & upcoming work (1):", rendered)
        self.assertIn("[working] mac:explore", rendered)

    def test_mcp_stdio_server_supports_newline_and_content_length_framing(self) -> None:
        # 1. Newline-delimited JSON-RPC (standard MCP stdio)
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "ops_team_announce_work",
                    "arguments": {
                        "key": "shop-bundles",
                        "summary": "Updating seasonal plant bundles on MacBook",
                        "status": "working",
                        "paths": "contexts/realise",
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "ops_team_notify", "arguments": {"text": "Check bundle count after deploy", "asked": "watch"}},
            },
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "ops_team_pulse", "arguments": {}},
            },
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {"name": "ops_team_note", "arguments": {"item": 999, "text": "missing"}},
            },
        ]
        in_buf = io.BytesIO(b"".join(json.dumps(r).encode("utf-8") + b"\n" for r in requests))
        out_buf = io.BytesIO()
        self.assertEqual(team_mcp.serve_stdio(str(self.sock), in_buf, out_buf), 0)
        replies = [json.loads(line.decode("utf-8")) for line in out_buf.getvalue().splitlines() if line.strip()]
        self.assertEqual([r["id"] for r in replies], [1, 2, 3, 4, 5, 6])
        self.assertEqual(replies[0]["result"]["protocolVersion"], "2025-03-26")
        tool_names = {t["name"] for t in replies[1]["result"]["tools"]}
        self.assertIn("ops_team_pulse", tool_names)
        self.assertIn("ops_team_announce_work", tool_names)
        pulse_data = json.loads(replies[4]["result"]["content"][0]["text"])
        self.assertEqual(pulse_data["active_work"][0]["key"], "shop-bundles")
        self.assertTrue(pulse_data["active_work"][0]["host"])
        self.assertEqual(pulse_data["recent_feedback"][0]["asked"], "watch")
        # Board refusal is surfaced cleanly as MCP `isError: True` without crashing the server.
        self.assertTrue(replies[5]["result"]["isError"])
        self.assertIn("Refused:", replies[5]["result"]["content"][0]["text"])

        # 2. Content-Length framed JSON-RPC
        raw_req = json.dumps({"jsonrpc": "2.0", "id": 99, "method": "ping"}).encode("utf-8")
        hdr_in = io.BytesIO(f"Content-Length: {len(raw_req)}\r\n\r\n".encode("ascii") + raw_req)
        hdr_out = io.BytesIO()
        self.assertEqual(team_mcp.serve_stdio(str(self.sock), hdr_in, hdr_out), 0)
        self.assertIn(b"Content-Length:", hdr_out.getvalue())
        self.assertIn(b'"id": 99', hdr_out.getvalue())


if __name__ == "__main__":
    unittest.main()
