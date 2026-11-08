"""Build a candidate commit by merging queued branches in order."""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

_AUTHOR_NAME = "agentcommit"
_AUTHOR_EMAIL = "agentcommit@localhost"


@dataclass
class BatchResult:
    sha: str
    included: list = field(default_factory=list)
    conflicts: dict = field(default_factory=dict)


def _run(
    repo: Path,
    args: list[str],
    *,
    env: dict[str, str] | None = None,
    input: str | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        input=input,
    )


def _resolve(repo: Path, rev: object) -> str:
    if not isinstance(rev, str) or not rev or rev.startswith("-"):
        raise ValueError(f"invalid revision: {rev!r}")
    proc = _run(repo, ["rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"])
    sha = proc.stdout.strip()
    if proc.returncode != 0 or not sha:
        raise ValueError(f"unknown revision: {rev!r}")
    return sha


def _is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
    proc = _run(repo, ["merge-base", "--is-ancestor", ancestor, descendant])
    if proc.returncode == 0:
        return True
    if proc.returncode == 1:
        return False
    raise RuntimeError(proc.stderr.strip() or "git merge-base failed")


def build_candidate(repo: str | Path, base: str, items: list) -> BatchResult:
    """Merge ``items`` onto ``base`` without moving any ref."""
    repo = Path(repo)
    base_sha = _resolve(repo, base)
    resolved = [(key, _resolve(repo, sha)) for key, sha in items]

    env = dict(os.environ)
    env.update(
        GIT_AUTHOR_NAME=_AUTHOR_NAME,
        GIT_AUTHOR_EMAIL=_AUTHOR_EMAIL,
        GIT_COMMITTER_NAME=_AUTHOR_NAME,
        GIT_COMMITTER_EMAIL=_AUTHOR_EMAIL,
    )

    candidate = base_sha
    included: list = []
    conflicts: dict = {}

    for key, sha in resolved:
        if _is_ancestor(repo, sha, candidate):
            included.append(key)
            continue

        merged = _run(
            repo,
            [
                "merge-tree",
                "--write-tree",
                "-z",
                "--name-only",
                "--no-messages",
                candidate,
                sha,
            ],
        )
        entries = merged.stdout.split("\0")
        if merged.returncode == 0:
            tree = entries[0] if entries else ""
            if not tree:
                raise RuntimeError("git merge-tree produced no tree")
            commit = _run(
                repo,
                ["commit-tree", tree, "-p", candidate, "-p", sha],
                env=env,
                input=f"Merge queue: {key}\n",
            )
            if commit.returncode != 0:
                raise RuntimeError(
                    commit.stderr.strip() or "git commit-tree failed"
                )
            candidate = commit.stdout.strip()
            included.append(key)
            continue

        if merged.returncode == 1:
            paths: list[str] = []
            for entry in entries[1:]:
                if entry == "":
                    break
                paths.append(entry)
            conflicts[key] = sorted(set(paths))
            continue

        raise RuntimeError(merged.stderr.strip() or "git merge-tree failed")

    return BatchResult(candidate, included, conflicts)
