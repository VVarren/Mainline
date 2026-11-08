"""Find the queue merge that broke main and revert it."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from . import mergequeue
from .gitwrite import update_branch

_AUTHOR_NAME = "agentcommit"
_AUTHOR_EMAIL = "agentcommit@localhost"


def _run(repo: Path, args: list[str], *, env: dict | None = None, input: str | None = None):
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        input=input,
    )


def _tip(repo: Path, branch: str) -> str:
    proc = _run(repo, ["rev-parse", "--verify", f"refs/heads/{branch}"])
    sha = proc.stdout.strip()
    if proc.returncode != 0 or not sha:
        raise RuntimeError(f"unknown branch: {branch!r}")
    return sha


def _first_parent(repo: Path, sha: str) -> str:
    proc = _run(repo, ["rev-parse", "--verify", f"{sha}^1"])
    parent = proc.stdout.strip()
    if proc.returncode != 0 or not parent:
        raise RuntimeError(f"commit has no first parent: {sha!r}")
    return parent


def _result(status: str, entry: str | None, revert_sha: str | None, ci_runs: int) -> dict:
    return {"status": status, "entry": entry, "revert_sha": revert_sha, "ci_runs": ci_runs}


def _queue_merges(repo: Path, db, repo_name: str, tip: str, window: int) -> list[tuple]:
    out = _run(
        repo,
        ["log", "--first-parent", "-n", str(window), "--format=%H%x00%s", tip],
    )
    if out.returncode != 0:
        raise RuntimeError(out.stderr.strip() or "git log failed")

    merges = []
    for line in out.stdout.splitlines():
        sha, sep, subject = line.partition("\0")
        if not sep or not subject.startswith("Merge queue: "):
            continue
        entry_id = subject[len("Merge queue: "):]
        entry = mergequeue.get(db, entry_id)
        if entry is None or entry.repo != repo_name or entry.status != "merged":
            continue
        merges.append((entry, sha))

    merges.reverse()  # oldest first
    return merges


def rollback(repo_path, db, repo, ci, *, branch: str = "main", window: int = 10) -> dict:
    """Revert the queue merge that first broke ``branch``, if it can be found."""
    if isinstance(window, bool) or not isinstance(window, int) or window < 1:
        raise ValueError("window must be an integer >= 1")

    repo_path = Path(repo_path)
    ci_runs = 0
    logs: dict[str, str] = {}

    def test(sha: str) -> bool:
        nonlocal ci_runs
        ci_runs += 1
        result = ci.run(repo_path, sha)
        logs[sha] = result.log
        return bool(result.passed)

    tip = _tip(repo_path, branch)
    if test(tip):
        return _result("ok", None, None, ci_runs)

    merges = _queue_merges(repo_path, db, repo, tip, window)
    if not merges:
        return _result("not_found", None, None, ci_runs)

    states = [_first_parent(repo_path, merges[0][1])]
    states.extend(sha for _, sha in merges)

    if not test(states[0]):
        return _result("not_found", None, None, ci_runs)
    if test(states[-1]):
        return _result("not_found", None, None, ci_runs)

    low, high = 1, len(states) - 1
    while low < high:
        mid = (low + high) // 2
        if test(states[mid]):
            low = mid + 1
        else:
            high = mid

    entry, culprit = merges[low - 1]
    log = logs.get(culprit, "")

    parent = _first_parent(repo_path, culprit)
    merged = _run(
        repo_path,
        [
            "merge-tree",
            "--write-tree",
            "-z",
            "--name-only",
            "--no-messages",
            f"--merge-base={culprit}",
            tip,
            parent,
        ],
    )
    if merged.returncode == 1:
        return _result("conflict", entry.id, None, ci_runs)
    if merged.returncode != 0:
        raise RuntimeError(merged.stderr.strip() or "git merge-tree failed")

    tree = merged.stdout.split("\0", 1)[0]
    if not tree:
        raise RuntimeError("git merge-tree produced no tree")

    env = dict(os.environ)
    env.update(
        GIT_AUTHOR_NAME=_AUTHOR_NAME,
        GIT_AUTHOR_EMAIL=_AUTHOR_EMAIL,
        GIT_COMMITTER_NAME=_AUTHOR_NAME,
        GIT_COMMITTER_EMAIL=_AUTHOR_EMAIL,
    )
    commit = _run(
        repo_path,
        ["commit-tree", tree, "-p", tip],
        env=env,
        input=f"Revert queue merge {entry.id}\n",
    )
    revert_sha = commit.stdout.strip()
    if commit.returncode != 0 or not revert_sha:
        raise RuntimeError(commit.stderr.strip() or "git commit-tree failed")

    if not update_branch(repo_path, branch, revert_sha, tip):
        return _result("moved", entry.id, None, ci_runs)

    mergequeue.finish(
        db,
        entry.id,
        status="reverted",
        log=log,
        merged_sha=entry.merged_sha,
        flaky=entry.flaky,
    )
    return _result("reverted", entry.id, revert_sha, ci_runs)
