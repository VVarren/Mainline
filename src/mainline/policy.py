"""Review policies and approval records."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

_REPO = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]*")
_BRANCH = re.compile(r"[A-Za-z0-9._/-]+")
_SHA = re.compile(r"[0-9a-f]{40}")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS approvals (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    repo TEXT NOT NULL,
    branch TEXT NOT NULL,
    sha TEXT NOT NULL,
    reviewer TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(repo, branch, sha, reviewer)
)
"""


@dataclass
class Policy:
    docs_patterns: tuple = ("*.md", "docs/")
    two_approval_patterns: tuple = ("billing/",)
    default_approvals: int = 1


def matches(path: str, pattern: str) -> bool:
    """Return True when ``path`` matches ``pattern``."""
    if pattern.endswith("/"):
        return ("/" + path).find("/" + pattern) != -1
    if pattern.startswith("*."):
        return path.rsplit("/", 1)[-1].endswith(pattern[1:])
    return path == pattern or path.endswith("/" + pattern)


def required_approvals(paths, policy: Policy | None = None) -> int:
    """Return how many approvals the changed ``paths`` require."""
    if policy is None:
        policy = Policy()
    if any(
        matches(path, pattern)
        for path in paths
        for pattern in policy.two_approval_patterns
    ):
        return max(policy.default_approvals, 2)
    return policy.default_approvals


def auto_approvable(paths, tests_trailers, policy: Policy | None = None) -> bool:
    """Return True when docs-only changes passed tests and need no review."""
    if policy is None:
        policy = Policy()
    paths = list(paths)
    if not paths:
        return False
    if not all(
        any(matches(path, pattern) for pattern in policy.docs_patterns)
        for path in paths
    ):
        return False
    if any(
        matches(path, pattern)
        for path in paths
        for pattern in policy.two_approval_patterns
    ):
        return False
    trailers = list(tests_trailers)
    return "passed" in trailers and "failed" not in trailers


def _validate_repo(repo: object) -> str:
    if not isinstance(repo, str) or _REPO.fullmatch(repo) is None:
        raise ValueError(f"invalid repo: {repo!r}")
    return repo


def _validate_branch(branch: object) -> str:
    if not isinstance(branch, str) or _BRANCH.fullmatch(branch) is None:
        raise ValueError(f"invalid branch: {branch!r}")
    if (
        branch.startswith("-")
        or branch.startswith("/")
        or branch.endswith("/")
        or branch.endswith(".lock")
        or ".." in branch
        or "//" in branch
    ):
        raise ValueError(f"invalid branch: {branch!r}")
    return branch


def _validate_sha(sha: object) -> str:
    if not isinstance(sha, str) or _SHA.fullmatch(sha) is None:
        raise ValueError(f"invalid sha: {sha!r}")
    return sha


def _validate_reviewer(reviewer: object) -> str:
    if (
        not isinstance(reviewer, str)
        or not 1 <= len(reviewer) <= 200
        or not reviewer.isprintable()
    ):
        raise ValueError(f"invalid reviewer: {reviewer!r}")
    return reviewer


def approve(db, *, repo: str, branch: str, sha: str, reviewer: str) -> bool:
    """Record one reviewer's approval of an exact sha, returning False if duplicate."""
    repo = _validate_repo(repo)
    branch = _validate_branch(branch)
    sha = _validate_sha(sha)
    reviewer = _validate_reviewer(reviewer)

    db = Path(db)
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db))
    try:
        conn.execute(_SCHEMA)
        try:
            conn.execute(
                "INSERT INTO approvals (repo, branch, sha, reviewer, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (repo, branch, sha, reviewer, datetime.now(timezone.utc).isoformat()),
            )
        except sqlite3.IntegrityError:
            return False
        conn.commit()
    finally:
        conn.close()
    return True


def approvals(db, repo: str, branch: str, sha: str) -> list[str]:
    """Return reviewers for exactly this sha, oldest first."""
    db = Path(db)
    if not db.exists():
        return []
    conn = sqlite3.connect(str(db))
    try:
        try:
            rows = conn.execute(
                "SELECT reviewer FROM approvals "
                "WHERE repo = ? AND branch = ? AND sha = ? ORDER BY seq",
                (repo, branch, sha),
            ).fetchall()
        except sqlite3.OperationalError:
            return []
    finally:
        conn.close()
    return [row[0] for row in rows]
