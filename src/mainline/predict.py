"""Predict overlap between an agent's planned changes and other agent branches."""

from __future__ import annotations

import subprocess
from pathlib import Path

from .gitwrite import _validate_path


def _run(repo: str | Path, args: list[str]) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), "-c", "core.quotePath=false", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"git {args[0]} failed"
        raise ValueError(detail)
    return proc.stdout


def _valid_rev(rev: object) -> bool:
    return isinstance(rev, str) and bool(rev) and not rev.startswith("-")


def _resolve(repo: str | Path, rev: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    resolved = proc.stdout.strip()
    if proc.returncode != 0 or not resolved:
        raise ValueError(f"unknown revision: {rev!r}")
    return resolved


def changed_paths(repo: str | Path, branch: str, base: str = "main") -> list[str]:
    """Return the files changed on ``branch`` since it split from ``base``."""
    if not _valid_rev(branch):
        raise ValueError(f"invalid branch: {branch!r}")
    if not _valid_rev(base):
        raise ValueError(f"invalid base: {base!r}")

    _resolve(repo, base)
    _resolve(repo, branch)

    out = _run(
        repo,
        ["diff", "--name-only", "-z", "--no-renames", f"{base}...{branch}"],
    )
    return sorted({entry for entry in out.split("\0") if entry})


def _overlaps(a: str, b: str) -> bool:
    if a == "" or b == "":
        return True
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def _normalize_requested(paths: object) -> list[str]:
    if not isinstance(paths, list) or not paths:
        raise ValueError("paths must be a non-empty list")
    normalized = []
    for path in paths:
        if not isinstance(path, str):
            raise ValueError(f"invalid path: {path!r}")
        if path == "":
            normalized.append("")
            continue
        if path.endswith("/"):
            path = path[:-1]
        normalized.append(_validate_path(path))
    return normalized


def overlapping_branches(
    repo: str | Path,
    paths: list[str],
    *,
    exclude_branch: str | None = None,
    base: str = "main",
) -> list[dict]:
    """Return agent branches whose changes overlap the requested ``paths``."""
    wanted = _normalize_requested(paths)
    if not _valid_rev(base):
        raise ValueError(f"invalid base: {base!r}")
    _resolve(repo, base)

    refs = _run(repo, ["for-each-ref", "--format=%(refname)", "refs/heads/agent/"])
    branches = sorted(
        ref[len("refs/heads/"):] for ref in refs.splitlines() if ref.startswith("refs/heads/")
    )

    results = []
    for branch in branches:
        if branch == exclude_branch:
            continue
        hits = [
            path
            for path in changed_paths(repo, branch, base)
            if any(_overlaps(path, wanted_path) for wanted_path in wanted)
        ]
        if hits:
            results.append({"branch": branch, "paths": sorted(set(hits))})
    return sorted(results, key=lambda item: item["branch"])
