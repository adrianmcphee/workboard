"""Exercise managed commands and session messages through the public CLI."""
from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from unittest.mock import patch

from tests.support import ProjectCase, sh
from workboard.cli import main


class ActivityTests(ProjectCase):
    def command(self, *args: str) -> tuple[int, str]:
        output = io.StringIO()
        with redirect_stdout(output):
            code = main(["--root", str(self.repo), *args])
        return code, output.getvalue()

    def test_run_preserves_arguments_and_exit_status(self) -> None:
        code, _ = self.command(
            "run", "--session", "desktop", "--harness", "agy", "--", sys.executable,
            "-c", "import sys; assert sys.argv[1] == 'two words'; sys.exit(7)", "two words",
        )
        self.assertEqual(code, 7)
        code, output = self.command("jobs", "--json")
        self.assertEqual(code, 0)
        job, = json.loads(output)
        self.assertEqual(job["session"], "desktop")
        self.assertEqual(job["harness"], "agy")
        self.assertEqual(job["argv"][-1], "two words")
        self.assertEqual(job["head"], sh(self.repo, "git", "rev-parse", "HEAD"))
        self.assertEqual(job["exit_code"], 7)
        self.assertEqual(job["state"], "exited")

    def test_messages_are_text_and_acknowledged_explicitly(self) -> None:
        self.command("run", "--session", "desktop", "--", sys.executable, "-c", "pass")
        body = "Please finish the proof. $(false)"
        code, output = self.command("message", "send", "desktop", body)
        self.assertEqual(code, 0)
        message_id = output.strip()
        for _ in range(2):
            _, output = self.command("message", "inbox", "desktop", "--json")
            message, = json.loads(output)
            self.assertEqual(message["body"], body)
            self.assertIsNone(message["acknowledged_at"])
        self.assertEqual(self.command("message", "ack", "desktop", message_id)[0], 0)
        _, output = self.command("message", "inbox", "desktop", "--json")
        self.assertEqual(json.loads(output), [])

    def test_move_check_shows_a_live_job_without_a_task_lease(self) -> None:
        source = Path(__file__).resolve().parents[1]
        ready = self.tmp / "ready"
        release = self.tmp / "release"
        with subprocess.Popen([
            sys.executable, "-m", "workboard", "--root", str(self.repo),
            "run", "--session", "live", "--", sys.executable, "-c",
            "from pathlib import Path; import sys,time\n"
            "Path(sys.argv[1]).touch()\n"
            "while not Path(sys.argv[2]).exists(): time.sleep(.02)",
            str(ready), str(release),
        ], cwd=source) as child:
            try:
                deadline = time.monotonic() + 5
                while not ready.exists() and child.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(ready.exists())
                code, output = self.command("move-check", "--json")
                self.assertEqual(code, 1)
                report = json.loads(output)
                self.assertEqual(report["tasks_in_flight"], {})
                job, = report["jobs_without_exit"]
                self.assertEqual((job["session"], job["state"]), ("live", "running"))
            finally:
                release.touch()
            self.assertEqual(child.wait(timeout=5), 0)
        self.assertEqual(self.command("move-check", "--json")[0], 0)

    def test_nested_job_and_redaction(self) -> None:
        source = Path(__file__).resolve().parents[1]
        script = (
            "import os,subprocess,sys; "
            "sys.exit(subprocess.call([sys.executable, '-m', 'workboard', 'run', '--', "
            "sys.executable, '-c', 'pass', '--token=secret-value', '--password', 'other-secret'], "
            f"env={{**os.environ, 'PYTHONPATH': {os.fspath(source)!r}}}))"
        )
        self.assertEqual(self.command("run", "--session", "nested", "--private", "--",
                                      sys.executable, "-c", script)[0], 0)
        _, output = self.command("jobs", "--json")
        child, parent = json.loads(output)
        self.assertEqual(child["parent_id"], parent["id"])
        self.assertEqual(child["session"], parent["session"])
        self.assertEqual(parent["argv"], [])
        self.assertEqual(child["argv"][-3:], ["--token=[redacted]", "--password", "[redacted]"])

    def test_external_activity_state_does_not_touch_the_project_board(self) -> None:
        state = self.tmp / "isolated-activity"
        with patch.dict(os.environ, {"WORKBOARD_ACTIVITY_STATE": str(state)}):
            self.assertEqual(self.command("run", "--session", "external", "--", sys.executable, "-c", "pass")[0], 0)
            _, output = self.command("jobs", "--json")
            self.assertEqual(json.loads(output)[0]["session"], "external")
        self.assertTrue((state / "workboard.db").is_file())
        _, output = self.command("jobs", "--json")
        self.assertEqual(json.loads(output), [])
