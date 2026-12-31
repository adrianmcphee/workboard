"""Git mechanics: one worktree per task, and landing as rebase, guard, then a locked fast-forward push."""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
from typing import Iterator

from . import compile_queue
from .config import Config

PUSH_RETRIES = 4
HANDOFF_TASK_PREFIX = "refs/workboard/tasks/"
HANDOFF_WIP_PREFIX = "refs/workboard/wip/"
SNAPSHOT_ENV = {
    "GIT_AUTHOR_NAME": "workboard-handoff",
    "GIT_AUTHOR_EMAIL": "workboard@localhost",
    "GIT_COMMITTER_NAME": "workboard-handoff",
    "GIT_COMMITTER_EMAIL": "workboard@localhost",
}


def task_ref(task_id: str) -> str:
    return f"{HANDOFF_TASK_PREFIX}{task_id}"


def wip_ref(task_id: str) -> str:
    return f"{HANDOFF_WIP_PREFIX}{task_id}"


def git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") or k.startswith(("GIT_AUTHOR", "GIT_COMMITTER", "GIT_SSH", "GIT_CONFIG"))}
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=False, env=env)


def out(cwd: Path, *args: str) -> str:
    result = git(cwd, *args)
    if result.returncode:
        raise RuntimeError(f"git {' '.join(args)}: {(result.stderr or result.stdout).strip()[-600:]}")
    return result.stdout.strip()


def _fetch_locked(cfg: Config) -> None:
    """Fetch while the caller owns the repository lock."""
    out(cfg.repo, "fetch", "--prune", cfg.remote)


def fetch(cfg: Config) -> None:
    with repo_lock(cfg):
        _fetch_locked(cfg)


@contextmanager
def repo_lock(cfg: Config) -> Iterator[None]:
    """Serialize local git fetch and worktree metadata operations across concurrent worker slots on one host."""
    cfg.state.mkdir(parents=True, exist_ok=True)
    with open(cfg.state / "repo.lock", "a+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _cache_ref(ref: str) -> str:
    suffix = ref[len("refs/workboard/"):] if ref.startswith("refs/workboard/") else ref.lstrip("/")
    return f"refs/workboard-cache/{suffix}"


def fetch_handoff_ref(cwd: Path, remote: str, ref: str, *, state: Path | None = None) -> str | None:
    """Fetch a remote handoff ref into a dedicated local cache ref so concurrent slots never race on FETCH_HEAD."""
    local_ref = _cache_ref(ref)
    if state is not None:
        state.mkdir(parents=True, exist_ok=True)
        with open(state / "repo.lock", "a+") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                res = git(cwd, "fetch", "--quiet", remote, f"+{ref}:{local_ref}")
                if res.returncode != 0:
                    return None
                return out(cwd, "rev-parse", "--verify", local_ref)
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)
    res = git(cwd, "fetch", "--quiet", remote, f"+{ref}:{local_ref}")
    if res.returncode != 0:
        return None
    return out(cwd, "rev-parse", "--verify", local_ref)


def _branch_holder(repo: Path, branch: str) -> Path | None:
    target = f"refs/heads/{branch}"
    current: Path | None = None
    for line in git(repo, "worktree", "list", "--porcelain").stdout.splitlines():
        if line.startswith("worktree "):
            current = Path(line[9:].strip()).resolve()
        elif line.startswith("branch ") and line[7:].strip() == target and current is not None:
            return current
    return None


def snapshot_wip(worktree: Path, max_bytes: int = 50_000_000) -> str:
    """Commit a dirty worktree's tracked and untracked edits on a scratch index without touching its files or index."""
    keep: list[str] = []
    untracked = git(worktree, "ls-files", "--others", "--exclude-standard", "-z").stdout.split("\0")
    for rel in (p for p in untracked if p):
        try:
            if (worktree / rel).stat().st_size <= max_bytes:
                keep.append(rel)
        except OSError:
            continue
    with tempfile.TemporaryDirectory(prefix="wb-wip-index-") as tmp:
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("GIT_") or k.startswith(("GIT_AUTHOR", "GIT_COMMITTER", "GIT_SSH", "GIT_CONFIG"))}
        env.update(SNAPSHOT_ENV)
        env["GIT_INDEX_FILE"] = str(Path(tmp) / "index")
        subprocess.run(["git", "-C", str(worktree), "read-tree", "HEAD"], env=env, check=True, capture_output=True)
        subprocess.run(["git", "-C", str(worktree), "add", "--update", "--", "."], env=env, check=True, capture_output=True)
        if keep:
            spec = Path(tmp) / "paths"
            spec.write_bytes(b"\0".join(p.encode() for p in keep))
            subprocess.run(["git", "-C", str(worktree), "add", "--pathspec-from-file", str(spec), "--pathspec-file-nul"],
                           env=env, check=True, capture_output=True)
        tree = subprocess.run(["git", "-C", str(worktree), "write-tree"], env=env, check=True,
                              capture_output=True, text=True).stdout.strip()
        parent = head(worktree)
        commit = subprocess.run(["git", "-C", str(worktree), "commit-tree", tree, "-p", parent, "-m",
                                 f"workboard wip snapshot for {worktree.name}"],
                                env=env, check=True, capture_output=True, text=True).stdout.strip()
    return commit


def push_handoff(cfg: Config, worktree: Path, task_id: str, *, include_wip: bool = False) -> tuple[str | None, str | None]:
    """Push committed progress to refs/workboard/tasks/<id> and optional dirty WIP to refs/workboard/wip/<id>."""
    remote = cfg.handoff_remote
    pushed_head: str | None = None
    pushed_wip: str | None = None
    if not include_wip or ahead(cfg, worktree) > 0:
        sha = head(worktree)
        out(worktree, "push", "--quiet", remote, f"+{sha}:{task_ref(task_id)}")
        pushed_head = sha
    if include_wip and dirty(worktree):
        wip = snapshot_wip(worktree)
        out(worktree, "push", "--quiet", remote, f"+{wip}:{wip_ref(task_id)}")
        pushed_wip = wip
    else:
        git(worktree, "push", "--quiet", remote, f":{wip_ref(task_id)}")
    return pushed_head, pushed_wip


def prune_handoff_refs(cfg: Config, task_id: str) -> None:
    remote = cfg.handoff_remote
    for ref in (task_ref(task_id), wip_ref(task_id)):
        git(cfg.repo, "push", "--quiet", remote, f":{ref}")


def verify_remote_candidate(cfg: Config, task_id: str, candidate_sha: str) -> tuple[bool, str]:
    """Confirm the candidate commit is the exact tip of refs/workboard/tasks/<id> on the handoff remote."""
    fetch(cfg)
    tip = fetch_handoff_ref(cfg.repo, cfg.handoff_remote, task_ref(task_id), state=cfg.state)
    if not tip:
        return False, f"handoff ref {task_ref(task_id)} was not found on {cfg.handoff_remote}"
    if tip != candidate_sha:
        return False, f"reported commit {candidate_sha[:12]} does not match {task_ref(task_id)} ({tip[:12]}) on {cfg.handoff_remote}"
    if int(out(cfg.repo, "rev-list", "--count", f"{cfg.remote_main}..{candidate_sha}") or 0) <= 0:
        return False, "the candidate has no commits ahead of main"
    if out(cfg.repo, "rev-list", "--merges", f"{cfg.remote_main}..{candidate_sha}"):
        return False, "the branch contains a merge commit; history must be linear"
    return True, candidate_sha


def _pick_clean_worktree(cfg: Config, task_id: str, role: str, wip_sha: str | None) -> tuple[Path, bool]:
    """Choose a worktree path without ever removing or overwriting uncommitted changes (Invariant 6)."""
    primary = cfg.worktree(task_id)
    if not (primary / ".git").exists() or not dirty(primary):
        return primary, False
    if role == "author" and wip_sha:
        try:
            parent = out(cfg.repo, "rev-parse", f"{wip_sha}^1")
            wip_tree = out(cfg.repo, "rev-parse", f"{wip_sha}^{{tree}}")
            local_wip = snapshot_wip(primary)
            local_tree = out(primary, "rev-parse", f"{local_wip}^{{tree}}")
            if head(primary) == parent and local_tree == wip_tree:
                return primary, True
        except Exception:
            pass
    for idx in range(1, 50):
        suffix = f"_{role}-{task_id}" if idx == 1 else f"_{role}-{task_id}-{idx}"
        alt = cfg.worktree(suffix)
        if not (alt / ".git").exists() or not dirty(alt):
            return alt, False
    raise RuntimeError(f"could not allocate a clean worktree for {task_id}")


def prepare_worktree(cfg: Config, task_id: str, branch: str, *, role: str,
                     candidate_sha: str | None = None, wip_sha: str | None = None,
                     use_refs: bool = False) -> Path:
    """Open or sync the task worktree, hydrating from refs/workboard/* when multi-machine handoff is active."""
    if not use_refs:
        return ensure_worktree(cfg, task_id, branch)
    fetch(cfg)
    remote = cfg.handoff_remote
    fetched_wip = (fetch_handoff_ref(cfg.repo, remote, wip_ref(task_id), state=cfg.state)
                   if (role == "author" and wip_sha) else None)
    with repo_lock(cfg):
        git(cfg.repo, "worktree", "prune")
        effective_wip = wip_sha if (fetched_wip and git(cfg.repo, "cat-file", "-t", str(wip_sha)).stdout.strip() == "commit") else fetched_wip
        path, already_matches = _pick_clean_worktree(cfg, task_id, role, effective_wip)
        if already_matches:
            return path
        path.parent.mkdir(parents=True, exist_ok=True)
        holder = _branch_holder(cfg.repo, branch)
        can_use_branch = holder is None or holder == path.resolve()

        if role in ("review", "land"):
            res = git(cfg.repo, "fetch", "--quiet", remote, f"+{task_ref(task_id)}:{_cache_ref(task_ref(task_id))}")
            tip = out(cfg.repo, "rev-parse", "--verify", _cache_ref(task_ref(task_id))) if res.returncode == 0 else None
            target = candidate_sha or tip
            if not target or git(cfg.repo, "cat-file", "-t", target).stdout.strip() != "commit":
                raise RuntimeError(f"candidate {target or task_ref(task_id)} is not available on {remote}")
            if not (path / ".git").exists():
                if role == "land" and can_use_branch:
                    out(cfg.repo, "worktree", "add", "-B", branch, str(path), target)
                else:
                    out(cfg.repo, "worktree", "add", "--detach", str(path), target)
            else:
                if role == "land" and can_use_branch:
                    out(path, "checkout", "--force", "-B", branch, target)
                else:
                    out(path, "checkout", "--force", "--detach", target)
                out(path, "clean", "-fdq")
            return path

        # Author checkout: restore dirty WIP snapshot if present, else task ref, else remote main.
        local_branch = branch if can_use_branch else f"{branch}-host"
        if not can_use_branch and _branch_holder(cfg.repo, local_branch) not in (None, path.resolve()):
            local_branch = f"{branch}-{os.getpid()}"
        if effective_wip:
            base = out(cfg.repo, "rev-parse", f"{effective_wip}^1")
            if not (path / ".git").exists():
                out(cfg.repo, "worktree", "add", "-B", local_branch, str(path), effective_wip)
            else:
                out(path, "checkout", "--force", "-B", local_branch, effective_wip)
                out(path, "clean", "-fdq")
            out(path, "reset", "--mixed", base)
            return path

        res = git(cfg.repo, "fetch", "--quiet", remote, f"+{task_ref(task_id)}:{_cache_ref(task_ref(task_id))}")
        tip = out(cfg.repo, "rev-parse", "--verify", _cache_ref(task_ref(task_id))) if res.returncode == 0 else None
        start = tip or cfg.remote_main
        if not (path / ".git").exists():
            out(cfg.repo, "worktree", "add", "-B", local_branch, str(path), start)
        else:
            out(path, "checkout", "--force", "-B", local_branch, start)
            out(path, "clean", "-fdq")
        return path


def ensure_worktree(cfg: Config, task_id: str, branch: str) -> Path:
    """Open the task's worktree from current main, or return the one a previous attempt left."""
    with repo_lock(cfg):
        path = cfg.worktree(task_id)
        if (path / ".git").exists():
            return path
        path.parent.mkdir(parents=True, exist_ok=True)
        git(cfg.repo, "worktree", "prune")
        if git(cfg.repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").returncode == 0:
            out(cfg.repo, "worktree", "add", str(path), branch)
        else:
            _fetch_locked(cfg)
            out(cfg.repo, "worktree", "add", "-b", branch, str(path), cfg.remote_main)
        return path


def head(worktree: Path) -> str:
    return out(worktree, "rev-parse", "HEAD")


def dirty(worktree: Path) -> str:
    return out(worktree, "status", "--porcelain=v1", "--untracked-files=all")


def ahead(cfg: Config, worktree: Path) -> int:
    return int(out(worktree, "rev-list", "--count", f"{cfg.remote_main}..HEAD") or 0)


def has_merges(cfg: Config, worktree: Path) -> bool:
    return bool(out(worktree, "rev-list", "--merges", f"{cfg.remote_main}..HEAD"))


def is_landed(cfg: Config, sha: str) -> bool:
    return git(cfg.repo, "merge-base", "--is-ancestor", sha, cfg.remote_main).returncode == 0


def run_guards(cfg: Config, worktree: Path, log: Path, env: dict[str, str] | None = None) -> tuple[bool, str]:
    """Run every guard command in the worktree. Returns (passed, failing command and its output tail)."""
    for command in cfg.guards:
        with open(log, "ab") as fh:
            fh.write(f"\n$ {command}\n".encode())
            fh.flush()
            result = subprocess.run(command, shell=True, cwd=str(worktree), stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, env={**os.environ, **compile_queue.env(cfg), **(env or {})}, check=False)
            fh.write(result.stdout)
        if result.returncode:
            tail = result.stdout.decode("utf-8", errors="replace")[-1500:]
            return False, f"guard failed: {command}\n{tail}"
    return True, ""


@contextmanager
def land_lock(cfg: Config, blocking: bool = True) -> Iterator[bool]:
    cfg.state.mkdir(parents=True, exist_ok=True)
    with open(cfg.state / "land.lock", "a+") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def delegated_land(cfg: Config, worktree: Path, log: Path, env: dict[str, str],
                   candidate_sha: str | None) -> tuple[bool, str]:
    with land_lock(cfg), tempfile.TemporaryDirectory(prefix="workboard-land-") as directory:
        source = head(worktree)
        if candidate_sha is not None and source != candidate_sha:
            return False, "the worktree no longer matches the approved candidate"
        receipt = Path(directory) / "result"
        command_env = {
            **os.environ, **compile_queue.env(cfg), **env,
            "WORKBOARD_SOURCE_OID": source,
            "WORKBOARD_LAND_RESULT": str(receipt),
        }
        with open(log, "ab") as fh:
            result = subprocess.run(cfg.land_command, shell=True, cwd=worktree, stdout=fh,
                                    stderr=subprocess.STDOUT, env=command_env, check=False)
        if result.returncode:
            return False, f"land command exited {result.returncode}"
        fetch(cfg)
        if is_landed(cfg, source):
            return True, source
        if not receipt.is_file():
            return False, "land command did not report the replayed commit"
        fields = receipt.read_text(encoding="ascii").split()
        if len(fields) != 2 or fields[0] != source:
            return False, "land command result does not match the candidate"
        landed = fields[1]
        if (len(landed) != len(source) or any(char not in "0123456789abcdef" for char in landed)
                or git(cfg.repo, "cat-file", "-t", landed).stdout.strip() != "commit"
                or not is_landed(cfg, landed)):
            return False, "reported landing commit is not on remote main"
        return True, landed


def land(cfg: Config, task_id: str, branch: str, log: Path,
         candidate_sha: str | None = None, *, use_refs: bool = False,
         worktree: Path | None = None) -> tuple[bool, str]:
    """Put one reviewed branch on main. Returns (True, landed sha) or (False, reason).

    Rebase and guards run outside the lock. The lock covers only fetch, check and push, and the
    push names the exact commit that was guarded. If main moved meanwhile, the loop starts again.
    """
    if worktree is None:
        if use_refs or (candidate_sha and not (cfg.worktree(task_id) / ".git").exists()):
            try:
                worktree = prepare_worktree(cfg, task_id, branch, role="land", candidate_sha=candidate_sha, use_refs=True)
            except Exception as exc:
                return False, str(exc)[:400]
        else:
            worktree = cfg.worktree(task_id)
    if not (worktree / ".git").exists():
        return False, "worktree missing"
    if dirty(worktree):
        return False, "worktree has uncommitted changes"
    if candidate_sha and not cfg.land_command and head(worktree) != candidate_sha:
        return False, "the worktree no longer matches the approved candidate"
    env = {"WORKBOARD_TASK": task_id, "WORKBOARD_BRANCH": branch}
    if cfg.land_command:
        return delegated_land(cfg, worktree, log, env, candidate_sha)
    for _ in range(PUSH_RETRIES):
        fetch(cfg)
        if has_merges(cfg, worktree):
            return False, "branch contains merge commits; history must be linear"
        rebase = git(worktree, "rebase", cfg.remote_main)
        if rebase.returncode:
            files = git(worktree, "diff", "--name-only", "--diff-filter=U").stdout.split()
            git(worktree, "rebase", "--abort")
            return False, "rebase conflict on: " + (", ".join(files) or "unknown files")
        ok, why = run_guards(cfg, worktree, log, env)
        if not ok:
            return False, f"after rebase, {why}"
        sha = head(worktree)
        with land_lock(cfg):
            fetch(cfg)
            if git(worktree, "merge-base", "--is-ancestor", cfg.remote_main, sha).returncode:
                continue  # main moved while guards ran: rebase again outside the lock
            push = git(worktree, "push", cfg.remote, f"{sha}:refs/heads/{cfg.main}")
            if push.returncode == 0:
                fetch(cfg)
                return True, sha
    return False, "main kept moving; push was rejected repeatedly"


def retire(cfg: Config, task_id: str, branch: str, landed_sha: str,
           candidate_sha: str | None = None, *, extra_worktree: Path | None = None,
           prune_remote_refs: bool = False) -> str:
    """Remove a landed task's worktree and branch. Never forces: a dirty worktree is left in place."""
    if prune_remote_refs:
        prune_handoff_refs(cfg, task_id)
    paths = [cfg.worktree(task_id)]
    if extra_worktree is not None and extra_worktree.resolve() != paths[0].resolve():
        paths.append(extra_worktree)
    for worktree in paths:
        if (worktree / ".git").exists():
            if dirty(worktree):
                return "kept: worktree has uncommitted changes"
            if cfg.land_command and head(worktree) not in (candidate_sha, landed_sha):
                return "kept: worktree moved past the candidate after landing"
            removed = git(cfg.repo, "worktree", "remove", str(worktree))
            if removed.returncode:
                return f"kept: {removed.stderr.strip()[-200:]}"
    tip = git(cfg.repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").stdout.strip()
    if tip and cfg.land_command:
        if tip not in (candidate_sha, landed_sha):
            return "kept: branch moved past the candidate after landing"
        removed = git(cfg.repo, "branch", "-D", branch)
        if removed.returncode:
            return f"kept: {removed.stderr.strip()[-200:]}"
    elif tip and (tip == landed_sha or is_landed(cfg, tip)):
        git(cfg.repo, "branch", "-D", branch)
    return "retired"


def commits_between(cfg: Config, older: str | None, newer: str) -> set[str] | None:
    args = ["rev-list", f"{older}..{newer}"] if older else ["rev-list", "--max-count=500", newer]
    result = git(cfg.repo, *args)
    return None if result.returncode else set(result.stdout.split())


def landed_tasks(conn: sqlite3.Connection, commits: set[str]) -> list[sqlite3.Row]:
    return [r for r in conn.execute("SELECT * FROM tasks WHERE status='DONE' AND landed_sha IS NOT NULL ORDER BY task_id")
            if r["landed_sha"] in commits]
