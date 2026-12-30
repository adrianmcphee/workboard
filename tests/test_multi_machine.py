"""Multi-machine tests: HTTP & SSH coordinator transports, capability tags, dirty WIP takeovers, security and ops bridge."""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import socketserver
import threading
import time
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from tests.support import FAKE, IDENTITY, sh
from workboard import audits, builds, cli, config, coordinator, dashboard, directives, gitops, queue, store, tasks, team
from workboard.worker import Worker
import sys
import tempfile


MASTER_TOML = """
[project]
name = "fleet"
tasks = "workboard/tasks"
rules = ["AGENTS.md"]

[limits]
max_coding = 4
max_attempts = 4
min_free_gib = 0
heartbeat_s = 1
heartbeat_ttl_s = 30

[review]
required = {review}
cross_harness = true
fallback_after_s = 180

[guards]
commands = [{guards}]

[build]
schedule = ["12:30", "20:30"]
command = "true"

[coordinator]
host = "master-linux"
tags = ["linux", "x86_64"]
bind = "127.0.0.1:0"

{extra_master}

[harness.alpha]
command = ["{python}", "{fake}"]
quota_patterns = ["usage limit"]
cooldown_min = 30
account = "{alpha_account}"

[harness.beta]
command = ["{python}", "{fake}"]
quota_patterns = ["usage limit"]
cooldown_min = 30
account = "{beta_account}"
"""

WORKER_TOML = """
[project]
name = "fleet"

[limits]
min_free_gib = 0
heartbeat_s = 1
heartbeat_ttl_s = 30

[guards]
commands = [{guards}]

[coordinator]
url = "{url}"
{token_line}
host = "{host}"
tags = [{tags}]

[harness.alpha]
command = ["{python}", "{fake}"]
quota_patterns = ["usage limit"]
cooldown_min = 30
account = "{alpha_account}"
{alpha_extra}

[harness.beta]
command = ["{python}", "{fake}"]
quota_patterns = ["usage limit"]
cooldown_min = 30
account = "{beta_account}"
{beta_extra}
"""


class MultiMachineCase(unittest.TestCase):
    review = "true"
    master_guards = ""
    linux_guards = ""
    macos_guards = ""
    extra_master = ""
    alpha_account = "acc-alpha"
    beta_account = "acc-beta"

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="wb-multi-", ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name).resolve()
        for key, value in IDENTITY.items():
            os.environ[key] = value
        os.environ.pop(coordinator.HOST_TOKEN_ENV, None)
        os.environ.pop(coordinator.SSH_BIN_ENV, None)

        self.remote = self.tmp / "remote.git"
        sh(self.tmp, "git", "init", "--bare", "-b", "main", str(self.remote))

        self.master_dir = self.tmp / "master"
        sh(self.tmp, "git", "clone", str(self.remote), str(self.master_dir))
        sh(self.master_dir, "git", "checkout", "-b", "main")
        (self.master_dir / "README.md").write_text("fleet project\n", encoding="utf-8")
        (self.master_dir / "AGENTS.md").write_text("Follow project rules strictly.\n", encoding="utf-8")
        (self.master_dir / ".gitignore").write_text(".workboard/\n.worktrees/\nworkboard.toml\n", encoding="utf-8")
        (self.master_dir / "workboard.toml").write_text(
            MASTER_TOML.format(
                python=sys.executable, fake=FAKE, review=self.review,
                guards=self.master_guards, extra_master=self.extra_master,
                alpha_account=self.alpha_account, beta_account=self.beta_account,
            ),
            encoding="utf-8",
        )
        sh(self.master_dir, "git", "add", "--", "README.md", "AGENTS.md", ".gitignore")
        sh(self.master_dir, "git", "commit", "-m", "initial")
        sh(self.master_dir, "git", "push", "-u", "origin", "main")

        self.master_cfg = config.load(self.master_dir)
        self.master_conn = store.connect(self.master_cfg)
        self.addCleanup(self.master_conn.close)

        self.server = coordinator.serve_http(self.master_cfg, "127.0.0.1:0")
        host, port = self.server.server_address[:2]
        self.url = f"http://{host}:{port}"
        self.server_thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.server_thread.start()
        self.addCleanup(self._stop_server)

        self.linux_info = coordinator.add_host(self.master_conn, "worker-linux", tags=["linux", "x86_64"])
        self.macos_info = coordinator.add_host(self.master_conn, "worker-macos", tags=["macos", "arm64", "xcode"])

        self.linux_dir, self.linux_cfg = self._make_worker_clone(
            "worker-linux", '"linux", "x86_64"', str(self.linux_info["token"]),
            guards=self.linux_guards,
        )
        self.macos_dir, self.macos_cfg = self._make_worker_clone(
            "worker-macos", '"macos", "arm64", "xcode"', str(self.macos_info["token"]),
            guards=self.macos_guards,
        )

    def _stop_server(self) -> None:
        try:
            self.server.shutdown()
            self.server.server_close()
        except Exception:
            pass

    def _make_worker_clone(self, host_id: str, tags_toml: str, token: str | None, *,
                           url: str | None = None, guards: str = "",
                           alpha_extra: str = "", beta_extra: str = "") -> tuple[Path, config.Config]:
        folder = self.tmp / host_id
        sh(self.tmp, "git", "clone", str(self.remote), str(folder))
        token_line = ""
        if token is not None:
            tok_path = self.tmp / f"{host_id}.token"
            tok_path.write_text(token + "\n", encoding="utf-8")
            os.chmod(tok_path, 0o600)
            token_line = f'token_file = "{tok_path}"'
        (folder / "workboard.toml").write_text(
            WORKER_TOML.format(
                python=sys.executable, fake=FAKE, guards=guards,
                url=url or self.url, token_line=token_line, host=host_id, tags=tags_toml,
                alpha_account=self.alpha_account, beta_account=self.beta_account,
                alpha_extra=alpha_extra, beta_extra=beta_extra,
            ),
            encoding="utf-8",
        )
        return folder, config.load(folder)

    def add_task(self, task_id: str, body: str = "Deliver the slice.", **fields: object) -> None:
        folder = self.master_cfg.tasks
        folder.mkdir(parents=True, exist_ok=True)
        head = "\n".join(f"{k}: {v}" for k, v in {"id": task_id, "title": f"Title {task_id}", **fields}.items())
        (folder / f"{task_id}.md").write_text(f"---\n{head}\n---\n{body}\n", encoding="utf-8")

    def sync_master(self) -> dict[str, object]:
        res = tasks.sync(self.master_conn, self.master_cfg)
        queue.refresh(self.master_conn, self.master_cfg)
        return res

    def status(self, task_id: str) -> str:
        return str(self.master_conn.execute("SELECT status FROM tasks WHERE task_id=?", (task_id,)).fetchone()[0])

    def row(self, task_id: str):
        return self.master_conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()

    def remote_files(self) -> set[str]:
        return set(sh(self.tmp, "git", "--git-dir", str(self.remote), "ls-tree", "--name-only", "main").split())

    def remote_workboard_refs(self) -> list[str]:
        out = sh(self.tmp, "git", "--git-dir", str(self.remote), "for-each-ref", "--format=%(refname)", "refs/workboard")
        return [line for line in out.splitlines() if line.strip()]


class CrossHostPipeline(MultiMachineCase):
    def test_cross_host_author_review_notes_handoff_and_coordinator_landing(self) -> None:
        self.add_task("slice-one", body="FAKE:notes\nFAKE:require-notes", paths="[src/one]")
        self.add_task("slice-two", depends_on="[slice-one]")
        self.assertEqual(self.sync_master()["errors"], [])

        # Worker clones do not have workboard/tasks/*.md; everything travels through the coordinator + git refs.
        self.assertFalse((self.linux_dir / "workboard" / "tasks").exists())
        self.assertFalse((self.macos_dir / "workboard" / "tasks").exists())

        Worker(self.linux_cfg, "alpha", once=True).run()
        self.assertEqual(self.status("slice-one"), "AWAITING_REVIEW")
        self.assertIn("refs/workboard/tasks/slice-one", self.remote_workboard_refs())
        self.assertNotIn("slice-one.txt", self.remote_files())

        # Independent harness on a different machine reviews the pushed ref (including notes.md) and approves;
        # the coordinator lands onto main and prunes refs/workboard/*.
        Worker(self.macos_cfg, "beta", once=True).run()
        row = self.row("slice-one")
        self.assertEqual((row["status"], row["author_harness"]), ("DONE", "alpha"))
        self.assertIn("slice-one.txt", self.remote_files())
        self.assertEqual(self.remote_workboard_refs(), [])
        self.assertEqual(self.status("slice-two"), "READY")

    def test_zero_loss_dirty_wip_takeover_across_hosts(self) -> None:
        # First create a tracked file on main so we can test both tracked edits and untracked files in WIP.
        (self.master_dir / "tracked.txt").write_text("original\n", encoding="utf-8")
        sh(self.master_dir, "git", "add", "--", "tracked.txt")
        sh(self.master_dir, "git", "commit", "-m", "add tracked")
        sh(self.master_dir, "git", "push", "origin", "main")

        # Custom agent script on macOS leaves 1 commit + 1 dirty tracked edit + 1 untracked file, then hits quota.
        dirty_agent = self.tmp / "dirty_quota_agent.py"
        dirty_agent.write_text(
            "import pathlib, subprocess, sys\n"
            "sys.stdin.read()\n"
            "pathlib.Path('committed.txt').write_text('from macos commit\\n')\n"
            "subprocess.run(['git', 'add', '--', 'committed.txt'], check=True)\n"
            "subprocess.run(['git', 'commit', '-m', 'partial macos commit'], check=True, capture_output=True)\n"
            "pathlib.Path('tracked.txt').write_text('edited on macos without commit\\n')\n"
            "pathlib.Path('untracked_wip.txt').write_text('untracked scratch on macos\\n')\n"
            "print('error: usage limit reached')\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        finish_agent = self.tmp / "finish_takeover_agent.py"
        finish_agent.write_text(
            "import json, pathlib, re, subprocess, sys\n"
            "prompt = sys.stdin.read()\n"
            "m = re.search(r'role=(\\S+) task=(\\S+) handoff=(\\S+) verdict=(\\S+)', prompt)\n"
            "role, verdict = m.group(1), pathlib.Path(m.group(4))\n"
            "if role == 'review':\n"
            "    verdict.write_text(json.dumps({'passed': True, 'summary': 'verified dirty takeover'}))\n"
            "    sys.exit(0)\n"
            "assert 'Earlier attempts on this task' in prompt, prompt\n"
            "assert pathlib.Path('committed.txt').read_text() == 'from macos commit\\n'\n"
            "assert pathlib.Path('tracked.txt').read_text() == 'edited on macos without commit\\n'\n"
            "assert pathlib.Path('untracked_wip.txt').read_text() == 'untracked scratch on macos\\n'\n"
            "subprocess.run(['git', 'add', '--', 'tracked.txt', 'untracked_wip.txt'], check=True)\n"
            "subprocess.run(['git', 'commit', '-m', 'finish macos wip on linux'], check=True, capture_output=True)\n",
            encoding="utf-8",
        )
        self.macos_cfg.harnesses["alpha"].command = [sys.executable, str(dirty_agent)]
        self.linux_cfg.harnesses["beta"].command = [sys.executable, str(finish_agent)]
        self.macos_cfg.harnesses["alpha_rev"] = self.macos_cfg.harnesses["alpha"]
        self.macos_cfg.harnesses["alpha"].command = [sys.executable, str(dirty_agent)]

        self.add_task("wip-handoff")
        self.sync_master()

        Worker(self.macos_cfg, "alpha", once=True).run()
        row1 = self.row("wip-handoff")
        self.assertEqual((row1["status"], row1["attempts"]), ("NEEDS_TAKEOVER", 0))
        self.assertIsNotNone(row1["wip_sha"])
        self.assertIn("refs/workboard/wip/wip-handoff", self.remote_workboard_refs())
        # Original dirty worktree on macOS was untouched (Invariant 6).
        self.assertTrue((self.macos_cfg.worktree("wip-handoff") / "untracked_wip.txt").is_file())

        # Linux worker takes over, sees both committed.txt AND dirty tracked.txt + untracked_wip.txt, and finishes!
        Worker(self.linux_cfg, "beta", once=True).run()
        self.assertEqual(self.status("wip-handoff"), "AWAITING_REVIEW")
        self.assertNotIn("refs/workboard/wip/wip-handoff", self.remote_workboard_refs())

        # Clear alpha cooldown and review on macOS using finish_agent.
        self.master_conn.execute("DELETE FROM harness_state")
        self.macos_cfg.harnesses["alpha"].command = [sys.executable, str(finish_agent)]
        Worker(self.macos_cfg, "alpha", once=True).run()
        self.assertEqual(self.status("wip-handoff"), "DONE")
        self.assertLessEqual({"committed.txt", "tracked.txt", "untracked_wip.txt"}, self.remote_files())
        self.assertEqual(
            sh(self.tmp, "git", "--git-dir", str(self.remote), "show", "main:tracked.txt"),
            "edited on macos without commit",
        )


class CapabilityRoutingAndDelegatedLanding(MultiMachineCase):
    master_guards = '"test ! -f macos-only.marker"'
    linux_guards = '"test ! -f macos-only.marker"'
    macos_guards = '"test -f macos-only.marker"'

    def test_requires_tags_route_authoring_and_delegate_platform_landing(self) -> None:
        self.add_task("swift-au", body="FAKE:file=macos-only.marker", requires="[macos, xcode]")
        self.sync_master()

        # Linux worker does not satisfy `requires: [macos, xcode]`.
        Worker(self.linux_cfg, "alpha", once=True).run()
        self.assertEqual(self.status("swift-au"), "READY")

        # macOS worker authors it and passes macOS guards (`test -f macos-only.marker`).
        Worker(self.macos_cfg, "alpha", once=True).run()
        self.assertEqual(self.status("swift-au"), "AWAITING_REVIEW")

        # Linux cross-harness worker reviews the diff and passes it; Master does NOT run Linux guards on a
        # `requires: [macos, xcode]` task, leaving it in LANDING for an authorized macOS lander.
        Worker(self.linux_cfg, "beta", once=True).run()
        self.assertEqual(self.status("swift-au"), "LANDING")

        # Before `--can-land` is granted, interventions surfaces `missing_landing_host` and macOS cannot land.
        snap = dashboard.snapshot(self.master_cfg)
        kinds = {c["kind"] for c in snap["interventions"]}
        self.assertIn("missing_landing_host", kinds)
        Worker(self.macos_cfg, "alpha", once=True).run()
        self.assertEqual(self.status("swift-au"), "LANDING")

        # Advance main concurrently to prove delegated landing rebases cleanly and Master verifies ancestry.
        (self.master_dir / "linux-side.txt").write_text("concurrent commit\n", encoding="utf-8")
        sh(self.master_dir, "git", "add", "--", "linux-side.txt")
        sh(self.master_dir, "git", "commit", "-m", "concurrent main advance")
        sh(self.master_dir, "git", "push", "origin", "main")
        old_main = sh(self.tmp, "git", "--git-dir", str(self.remote), "rev-parse", "main")

        # Authorize worker-macos for delegated platform landing.
        coordinator.set_host_can_land(self.master_conn, "worker-macos", True)

        # Verify Master rejects an unbound/spoofed landing commit before accepting the real delegated landing.
        claim = coordinator.RemoteClient(self.macos_cfg).call("task.claim_landing", {"worker": "spoof", "pid": 99})
        self.assertTrue(claim["claimed"])
        bad = coordinator.RemoteClient(self.macos_cfg).call("task.finish_landing", {
            "task_id": "swift-au", "token": claim["token"], "ok": True, "landed_sha": old_main,
        })
        self.assertEqual(bad["status"], "NEEDS_TAKEOVER")

        # Re-author/review quickly or move back through clean macOS author + review + real delegated landing.
        Worker(self.macos_cfg, "alpha", once=True).run()
        Worker(self.linux_cfg, "beta", once=True).run()
        self.assertEqual(self.status("swift-au"), "LANDING")
        Worker(self.macos_cfg, "alpha", once=True).run()
        self.assertEqual(self.status("swift-au"), "DONE")
        self.assertLessEqual({"macos-only.marker", "linux-side.txt"}, self.remote_files())
        self.assertEqual(self.remote_workboard_refs(), [])


class SecurityAndFailureModes(MultiMachineCase):
    def test_bind_guard_refuses_public_or_wildcard_without_tls_termination(self) -> None:
        for unsafe in ("0.0.0.0:8790", "[::]:8790", "8.8.8.8:8790"):
            with self.assertRaises(config.ConfigError):
                coordinator.validate_bind_address(unsafe, tls_terminated=False)
        for allowed in ("127.0.0.1:8790", "localhost:8790", "192.168.1.50:8790", "10.0.0.5:8790",
                        "100.100.10.20:8790", "[::1]:8790", "[fd12:3456::1]:8790"):
            host, port = coordinator.validate_bind_address(allowed, tls_terminated=False)
            self.assertEqual(port, 8790)
        self.assertEqual(coordinator.validate_bind_address("0.0.0.0:8790", tls_terminated=True), ("0.0.0.0", 8790))

    def test_worker_token_cannot_spoof_host_or_run_operator_mutations_and_revocation_reclaims_leases(self) -> None:
        self.add_task("sec-task")
        self.sync_master()

        linux_client = coordinator.RemoteClient(self.linux_cfg)
        # Attempt to spoof worker-macos in params; coordinator pins identity to bearer token's host_id.
        claim = linux_client.call("task.claim", {
            "host_id": "worker-macos", "harness": "alpha", "worker": "w1", "pid": 123,
        })
        self.assertTrue(claim["claimed"])
        self.assertEqual(self.row("sec-task")["lease_host"], "worker-linux")

        # Worker HTTP token cannot invoke operator mutations.
        for op_method, op_params in (
            ("task.cancel", {"task": "sec-task"}),
            ("directive.set", {"mode": "pause_claims", "message": "nope"}),
            ("control.act", {"op": "cancel", "args": {"task": "sec-task"}}),
        ):
            with self.assertRaises(coordinator.CoordinatorError):
                linux_client.call(op_method, op_params)

        # Revoking worker-linux immediately invalidates its token and reclaims its active lease.
        coordinator.revoke_host(self.master_conn, self.master_cfg, "worker-linux")
        self.assertEqual((self.status("sec-task"), self.row("sec-task")["reason"]), ("NEEDS_TAKEOVER", "host_revoked"))
        with self.assertRaises(coordinator.CoordinatorError):
            linux_client.call("host.sync", {})

        # Unauthenticated HTTP request returns 403.
        req = Request(self.url + "/v1/rpc", data=b'{"method":"status.snapshot"}', method="POST",
                      headers={"Content-Type": "application/json"})
        with self.assertRaises(HTTPError) as ctx:
            urlopen(req, timeout=5)
        self.assertEqual(ctx.exception.code, 403)

    def test_coordinator_rejects_mismatched_reported_commit_sha_and_caches_idempotent_receipts(self) -> None:
        self.add_task("mismatch")
        self.sync_master()
        client = coordinator.RemoteClient(self.linux_cfg)

        claim = client.call("task.claim", {"harness": "alpha", "worker": "w1", "pid": 111})
        wt = gitops.prepare_worktree(self.linux_cfg, "mismatch", str(claim["branch"]), role="author", use_refs=True)
        (wt / "real.txt").write_text("pushed commit\n", encoding="utf-8")
        sh(wt, "git", "add", "--", "real.txt")
        sh(wt, "git", "commit", "-m", "pushed commit")
        pushed_sha, _ = gitops.push_handoff(self.linux_cfg, wt, "mismatch")
        (wt / "unpushed.txt").write_text("local only\n", encoding="utf-8")
        sh(wt, "git", "add", "--", "unpushed.txt")
        sh(wt, "git", "commit", "-m", "unpushed commit")
        wrong_sha = gitops.head(wt)
        self.assertNotEqual(pushed_sha, wrong_sha)

        res = client.call("task.finish_author", {
            "task_id": "mismatch", "token": claim["token"], "ok": True, "candidate_sha": wrong_sha,
        })
        self.assertEqual(res["status"], "NEEDS_TAKEOVER")
        self.assertIn("does not match refs/workboard/tasks/mismatch", self.row("mismatch")["reason"])

        # Reclaiming and reporting the true pushed SHA succeeds, and repeating finish_author with the same
        # lease token is idempotent (returns AWAITING_REVIEW without duplicating events).
        claim2 = client.call("task.claim", {"harness": "beta", "worker": "w2", "pid": 112})
        res_ok1 = client.call("task.finish_author", {
            "task_id": "mismatch", "token": claim2["token"], "ok": True, "candidate_sha": pushed_sha,
        })
        ev_count = self.master_conn.execute("SELECT COUNT(*) FROM events WHERE task_id='mismatch'").fetchone()[0]
        res_ok2 = client.call("task.finish_author", {
            "task_id": "mismatch", "token": claim2["token"], "ok": True, "candidate_sha": pushed_sha,
        })
        self.assertEqual((res_ok1["status"], res_ok2["status"]), ("AWAITING_REVIEW", "AWAITING_REVIEW"))
        self.assertEqual(
            self.master_conn.execute("SELECT COUNT(*) FROM events WHERE task_id='mismatch'").fetchone()[0],
            ev_count,
        )

    def test_host_drain_holds_authoring_while_allowing_reviews(self) -> None:
        self.add_task("t1")
        self.add_task("t2")
        self.sync_master()

        Worker(self.macos_cfg, "alpha", once=True).run()  # t1 -> AWAITING_REVIEW
        coordinator.set_host_draining(self.master_conn, "worker-linux", True)

        # Draining host still reviews t1 so in-flight work lands...
        Worker(self.linux_cfg, "beta", once=True).run()
        self.assertEqual(self.status("t1"), "DONE")

        # ...but refuses new authoring on t2 while worker-macos can still claim t2.
        Worker(self.linux_cfg, "beta", once=True).run()
        self.assertEqual(self.status("t2"), "READY")
        Worker(self.macos_cfg, "alpha", once=True).run()
        self.assertEqual(self.status("t2"), "AWAITING_REVIEW")

    def test_worker_survives_coordinator_restart_mid_task_and_honours_abort_directive(self) -> None:
        # Restartable server bound on a fixed ephemeral port with SO_REUSEADDR.
        class ReusableServer(coordinator.ThreadingHTTPServer):
            allow_reuse_address = True

        srv1 = ReusableServer(("127.0.0.1", 0), coordinator.make_http_handler(self.master_cfg))
        host, port = srv1.server_address[:2]
        restart_url = f"http://{host}:{port}"
        t1 = threading.Thread(target=srv1.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t1.start()
        srv2_holder: list[socketserver.BaseServer] = []
        self.addCleanup(lambda: [s.shutdown() or s.server_close() for s in [srv1, *srv2_holder] if getattr(s, "fileno", lambda: -1)() >= 0])

        r_dir = self.tmp / "restart-worker"
        sh(self.tmp, "git", "clone", str(self.remote), str(r_dir))
        tok_path = self.tmp / "restart.token"
        tok_path.write_text(str(self.linux_info["token"]) + "\n", encoding="utf-8")
        (r_dir / "workboard.toml").write_text(
            WORKER_TOML.format(
                python=sys.executable, fake=FAKE, guards="", url=restart_url,
                token_line=f'token_file = "{tok_path}"', host="worker-linux", tags='"linux", "x86_64"',
                alpha_account=self.alpha_account, beta_account=self.beta_account,
                alpha_extra="", beta_extra="",
            ),
            encoding="utf-8",
        )
        r_cfg = config.load(r_dir)

        self.add_task("slow-survive", body="FAKE:sleep=2.2")
        self.sync_master()

        def bounce_coordinator() -> None:
            time.sleep(0.6)
            srv1.shutdown()
            srv1.server_close()
            time.sleep(0.9)  # down across a 1s heartbeat tick
            srv2 = ReusableServer((host, port), coordinator.make_http_handler(self.master_cfg))
            srv2_holder.append(srv2)
            threading.Thread(target=srv2.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

        bouncer = threading.Thread(target=bounce_coordinator, daemon=True)
        bouncer.start()
        Worker(r_cfg, "alpha", once=True).run()
        bouncer.join(timeout=5)
        self.assertEqual(self.status("slow-survive"), "AWAITING_REVIEW")

        # Finish reviewing slow-survive first so the next claim picks up abort-me.
        Worker(r_cfg, "beta", once=True).run()
        self.assertEqual(self.status("slow-survive"), "DONE")

        # Now test live `abort_leases` directive stopping a remote worker mid-run without spending an attempt.
        self.add_task("abort-me", body="FAKE:sleep=4.0")
        self.sync_master()

        def issue_abort() -> None:
            time.sleep(0.7)
            with contextlib.closing(store.connect(self.master_cfg)) as t_conn:
                directives.set_directive(t_conn, mode="abort_leases", message="hold this slice",
                                         task_id="abort-me", actor="test")

        aborter = threading.Thread(target=issue_abort, daemon=True)
        aborter.start()
        Worker(r_cfg, "beta", once=True).run()
        aborter.join(timeout=5)
        aborted_row = self.row("abort-me")
        self.assertEqual((aborted_row["status"], aborted_row["attempts"]), ("NEEDS_TAKEOVER", 0))
        self.assertIn("D-0001", aborted_row["reason"])


class SshTransportAuditsUsageAndOpsBridge(MultiMachineCase):
    def _install_local_ssh_shim(self) -> Path:
        """Stand-in `ssh` binary that runs the remote command locally so tests exercise ssh:// with no network."""
        shim = self.tmp / "fake-ssh"
        shim.write_text(
            f"#!{sys.executable}\n"
            "import os, subprocess, sys\n"
            "cmd = sys.argv[-1]\n"
            f"env = {{**os.environ, 'PYTHONPATH': {str(Path(__file__).resolve().parent.parent)!r}}}\n"
            f"cmd = cmd.replace('workboard ', {sys.executable!r} + ' -m workboard ', 1)\n"
            "res = subprocess.run(['/bin/sh', '-c', cmd], env=env)\n"
            "sys.exit(res.returncode)\n",
            encoding="utf-8",
        )
        shim.chmod(0o755)
        os.environ[coordinator.SSH_BIN_ENV] = str(shim)
        return shim

    def test_ssh_transport_auto_registers_runs_audits_with_evidence_and_remote_cli(self) -> None:
        self._install_local_ssh_shim()
        ssh_url = f"ssh://launch{self.master_dir}"
        ssh_dir = self.tmp / "ssh-macbook"
        sh(self.tmp, "git", "clone", str(self.remote), str(ssh_dir))
        (ssh_dir / "workboard.toml").write_text(
            WORKER_TOML.format(
                python=sys.executable, fake=FAKE, guards="", url=ssh_url,
                token_line="", host="ssh-macbook", tags='"macos", "arm64"',
                alpha_account=self.alpha_account, beta_account=self.beta_account,
                alpha_extra="", beta_extra="",
            ),
            encoding="utf-8",
        )
        ssh_cfg = config.load(ssh_dir)

        # Author on ssh-macbook, review on worker-linux, land, build, then run a distributed audit!
        self.add_task("audited-slice", body="FAKE:audit-finding=audited-slice\nFAKE:audit-evidence")
        self.sync_master()
        Worker(ssh_cfg, "alpha", once=True).run()
        self.assertEqual(self.status("audited-slice"), "AWAITING_REVIEW")
        Worker(self.linux_cfg, "beta", once=True).run()
        self.assertEqual(self.status("audited-slice"), "DONE")

        # Remote CLI status, board, show and directive commands over ssh://
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(cli.main(["--root", str(ssh_dir), "status", "--json"]), 0)
        snap = json.loads(buf.getvalue())
        self.assertTrue(any(h["host_id"] == "ssh-macbook" and h["can_land"] for h in snap["hosts"]))

        # Build and open audit with a macos-only checklist; verify remote auditor uploads evidence to Master!
        builds.run(self.master_cfg, self.master_conn)
        check_dir = self.master_cfg.audit_checklists
        check_dir.mkdir(parents=True, exist_ok=True)
        (check_dir / "macos-ux.md").write_text(
            "---\nid: macos-ux\ntitle: macOS UX pass\nrequires: [macos]\n---\nFAKE:audit-finding=audited-slice\nFAKE:audit-evidence\n",
            encoding="utf-8",
        )
        opened = audits.open_audit(self.master_cfg, self.master_conn)
        self.assertTrue(opened["opened"])

        # ssh-macbook runs the slice + macos-ux checklist jobs and uploads proof.txt evidence; linux runs triage!
        Worker(ssh_cfg, "beta", once=True).run()
        Worker(ssh_cfg, "beta", once=True).run()
        Worker(self.linux_cfg, "alpha", once=True).run()  # triage queues fix-rc-0001!

        finding = self.master_conn.execute("SELECT * FROM findings WHERE finding_id='F-0001'").fetchone()
        self.assertIsNotNone(finding)
        self.assertEqual(finding["state"], "fix-scheduled")
        self.assertEqual(finding["fix_task"], "fix-rc-0001")
        note = self.master_conn.execute("SELECT evidence_json FROM finding_notes WHERE finding_id='F-0001' ORDER BY id LIMIT 1").fetchone()
        ev_records = json.loads(note[0])
        self.assertEqual(len(ev_records), 1)
        self.assertTrue(Path(ev_records[0]["path"]).is_file())

    def test_shared_subscription_account_paces_across_hosts(self) -> None:
        # Both hosts use `acc-alpha` for harness `alpha`; put `acc-alpha` at reserve (1% remaining, resets in 24h).
        from datetime import datetime, timedelta, timezone
        reset_iso = (datetime.now(timezone.utc) + timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
        usage_cmd = [
            sys.executable, "-c",
            f'import json; print(json.dumps({{"windows":[{{"label":"weekly","used_pct":99.0,"resets_at":"{reset_iso}","window_hours":168}}]}}))',
        ]
        for cfg_obj in (self.linux_cfg, self.macos_cfg):
            cfg_obj.harnesses["alpha"].usage = "command"
            cfg_obj.harnesses["alpha"].usage_command = usage_cmd

        self.add_task("paced-task")
        self.sync_master()

        # Sync telemetry from macOS; Master groups `acc-alpha` once and refuses authoring on `alpha` on BOTH hosts!
        Worker(self.macos_cfg, "alpha", once=True).run()
        self.assertEqual(self.status("paced-task"), "READY")
        Worker(self.linux_cfg, "alpha", once=True).run()
        self.assertEqual(self.status("paced-task"), "READY")

        snap = dashboard.snapshot(self.master_cfg)
        accounts = [a for a in (snap["usage"].get("accounts") or []) if a["account"] == "acc-alpha"]
        self.assertEqual(len(accounts), 1)
        self.assertEqual(accounts[0]["pace"], "reserve")

        # `beta` (separate account `acc-beta`) authors cleanly, and `alpha` at reserve is still allowed to review!
        Worker(self.linux_cfg, "beta", once=True).run()
        self.assertEqual(self.status("paced-task"), "AWAITING_REVIEW")
        Worker(self.macos_cfg, "alpha", once=True).run()
        self.assertEqual(self.status("paced-task"), "DONE")

    def test_cross_host_jobs_messages_and_operational_team_board_bridge(self) -> None:
        # Start a real `workboard team` Unix socket server to test `[team_board]` active_work + pull-team + landing note!
        # macOS AF_UNIX paths have a 104-byte limit, so bind the socket in a short /tmp folder.
        sock_holder = tempfile.TemporaryDirectory(prefix="wbt-", dir="/tmp")
        self.addCleanup(sock_holder.cleanup)
        sock_path = Path(sock_holder.name) / "b.sock"
        uid = os.getuid()
        team_settings = {
            "person": "Adrian",
            "person_uid": None,
            "members": {
                "fix": {"uid": uid, "checks": True},
                "watch": {"uid": uid + 1, "checks": True},
            },
            "duties": [],
        }
        t_board = team.Team(self.tmp / "team.db", team_settings)
        t_srv = team.Server(t_board, sock_path)
        t_thread = threading.Thread(target=t_srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t_thread.start()
        self.addCleanup(lambda: (t_srv.shutdown(), t_srv.server_close()))

        self.master_cfg.team_board_socket = str(sock_path)
        item_res = team.request("add", {"kind": "chore", "title": "Add garden export button", "next": "ship button"}, str(sock_path))
        item_id = int(item_res["item"])

        # Pull actionable item from the operational team board into the coding queue!
        pulled = coordinator.pull_team_items(self.master_cfg, self.master_conn)
        self.assertEqual(len(pulled["queued"]), 1)
        tid = pulled["queued"][0]

        Worker(self.linux_cfg, "alpha", once=True).run()
        pulse_mid = team.request("pulse", {}, str(sock_path))
        active_mid = {w["key"]: w for w in pulse_mid["active_work"]}
        self.assertEqual(active_mid[f"wb:{tid}"]["status"], "staged")

        Worker(self.macos_cfg, "beta", once=True).run()
        self.assertEqual(self.status(tid), "DONE")
        pulse_end = team.request("pulse", {}, str(sock_path))
        active_end = {w["key"]: w for w in pulse_end["active_work"]}
        self.assertEqual(active_end[f"wb:{tid}"]["status"], "landed")
        hist = team.request("history", {"item": item_id}, str(sock_path))
        self.assertTrue(any("Workboard landed slice" in (e.get("body") or "") for e in hist["timeline"]))

        # Cross-host foreground job & session message round-trip!
        self.assertEqual(
            cli.main(["--root", str(self.macos_dir), "run", "--session", "mac-dev", "--", sys.executable, "-c", "pass"]),
            0,
        )
        jbuf = io.StringIO()
        with contextlib.redirect_stdout(jbuf):
            self.assertEqual(cli.main(["--root", str(self.linux_dir), "jobs", "--session", "mac-dev", "--json"]), 0)
        jobs = json.loads(jbuf.getvalue())
        self.assertEqual((len(jobs), jobs[0]["host"], jobs[0]["exit_code"]), (1, "worker-macos", 0))

        mbuf = io.StringIO()
        with contextlib.redirect_stdout(mbuf):
            self.assertEqual(cli.main(["--root", str(self.linux_dir), "message", "send", "mac-dev", "ready on launch"]), 0)
        msg_id = mbuf.getvalue().strip()
        ibuf = io.StringIO()
        with contextlib.redirect_stdout(ibuf):
            self.assertEqual(cli.main(["--root", str(self.macos_dir), "message", "inbox", "mac-dev", "--json"]), 0)
        inbox = json.loads(ibuf.getvalue())
        self.assertEqual((len(inbox), inbox[0]["id"], inbox[0]["body"]), (1, msg_id, "ready on launch"))
        self.assertEqual(cli.main(["--root", str(self.macos_dir), "message", "ack", "mac-dev", msg_id]), 0)

    def test_roaming_fallback_urls_and_offline_finish_spool(self) -> None:
        # 1. Configure a dead primary LAN URL (`127.0.0.1:1`) + live fallback URL (`self.url`) to simulate leaving home LAN.
        roam_dir = self.tmp / "roaming-macbook"
        sh(self.tmp, "git", "clone", str(self.remote), str(roam_dir))
        tok_path = self.tmp / "roam.token"
        tok_path.write_text(str(self.macos_info["token"]) + "\n", encoding="utf-8")
        (roam_dir / "workboard.toml").write_text(
            WORKER_TOML.format(
                python=sys.executable, fake=FAKE, guards="",
                url="http://127.0.0.1:1",
                token_line=f'fallback_urls = ["{self.url}"]\ntoken_file = "{tok_path}"',
                host="worker-macos", tags='"macos", "arm64", "xcode"',
                alpha_account=self.alpha_account, beta_account=self.beta_account,
                alpha_extra="", beta_extra="",
            ),
            encoding="utf-8",
        )
        roam_cfg = config.load(roam_dir)

        self.add_task("roam-slice", body="FAKE:sleep=1.2")
        self.sync_master()

        # Worker fails over from dead primary URL to fallback_urls[0], claims roam-slice, AND if the coordinator
        # drops completely right before finish_author, spools the result to pending-rpc.json for replay on reconnect!
        class DropServer(coordinator.ThreadingHTTPServer):
            allow_reuse_address = True

        srv = DropServer(("127.0.0.1", 0), coordinator.make_http_handler(self.master_cfg))
        host, port = srv.server_address[:2]
        drop_url = f"http://{host}:{port}"
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        roam_cfg.coordinator_fallback_urls = [drop_url]
        coordinator._PREFERRED_URL.clear()

        def cut_network() -> None:
            time.sleep(0.4)  # after claim succeeds, cut the coordinator completely
            srv.shutdown()
            srv.server_close()

        cutter = threading.Thread(target=cut_network, daemon=True)
        cutter.start()
        Worker(roam_cfg, "alpha", once=True).run()
        cutter.join(timeout=5)

        # While disconnected, the task is still CLAIMED on Master and spooled locally in pending-rpc.json!
        self.assertEqual(self.status("roam-slice"), "CLAIMED")
        self.assertTrue((roam_cfg.state / "pending-rpc.json").is_file())

        # Laptop reconnects (fallback points to live `self.url`): `workboard flush` replays the spooled finish!
        (roam_dir / "workboard.toml").write_text(
            WORKER_TOML.format(
                python=sys.executable, fake=FAKE, guards="",
                url="http://127.0.0.1:1",
                token_line=f'fallback_urls = ["{self.url}"]\ntoken_file = "{tok_path}"',
                host="worker-macos", tags='"macos", "arm64", "xcode"',
                alpha_account=self.alpha_account, beta_account=self.beta_account,
                alpha_extra="", beta_extra="",
            ),
            encoding="utf-8",
        )
        coordinator._PREFERRED_URL.clear()
        self.assertEqual(cli.main(["--root", str(roam_dir), "flush"]), 0)
        self.assertFalse((roam_cfg.state / "pending-rpc.json").exists())
        self.assertEqual(self.status("roam-slice"), "AWAITING_REVIEW")

        # Review on Linux and confirm it lands cleanly on main!
        Worker(self.linux_cfg, "beta", once=True).run()
        self.assertEqual(self.status("roam-slice"), "DONE")
        self.assertIn("roam-slice.txt", self.remote_files())

    def test_concurrent_multi_slot_single_harness_per_host_fleet(self) -> None:
        # Reproduce the real two-machine `workboard up` setup: master-linux runs 2 concurrent `alpha`
        # worker processes only, while worker-macos runs 2 concurrent `beta` worker processes only
        # (`can_land = True`), with 180s review fallback.
        from workboard import control
        coordinator.set_host_can_land(self.master_conn, "worker-macos", True)
        self.add_task("linux-api", requires="[linux]")
        self.add_task("mac-ui", requires="[macos]")
        self.add_task("shared-1")
        self.add_task("shared-2")
        self.sync_master()

        mac_conn = store.connect(self.macos_cfg)
        self.addCleanup(mac_conn.close)

        def stop_all() -> None:
            p1 = control.stop_now(self.macos_cfg, mac_conn, "beta")
            p2 = control.stop_now(self.master_cfg, self.master_conn, "alpha")
            control.wait_stopped(mac_conn, p1, timeout_s=5.0)
            control.wait_stopped(self.master_conn, p2, timeout_s=5.0)

        self.addCleanup(stop_all)
        start_t = time.time()
        control.set_slots(self.master_cfg, self.master_conn, "alpha", 2)
        control.set_slots(self.macos_cfg, mac_conn, "beta", 2)

        deadline = start_t + 30.0
        while time.time() < deadline:
            statuses = [self.status(t) for t in ("linux-api", "mac-ui", "shared-1", "shared-2")]
            if all(s == "DONE" for s in statuses):
                break
            time.sleep(0.3)
        elapsed = time.time() - start_t
        stop_all()

        for tid in ("linux-api", "mac-ui", "shared-1", "shared-2"):
            self.assertEqual(self.status(tid), "DONE", f"{tid} did not land")
        self.assertLess(elapsed, 30.0)
        self.assertEqual(self.row("linux-api")["author_harness"], "alpha")
        self.assertEqual(self.row("mac-ui")["author_harness"], "beta")
        self.assertLessEqual({"linux-api.txt", "mac-ui.txt", "shared-1.txt", "shared-2.txt"}, self.remote_files())


if __name__ == "__main__":
    unittest.main()
