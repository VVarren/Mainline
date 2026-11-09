"""Remember failed agent-branch pushes so they can be retried."""

from __future__ import annotations

import re
import sqlite3
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from .upstream import UpstreamError, push_branch

_URL_CREDENTIALS = re.compile(r"://[^/\s@]+@")
_TOKEN = re.compile(r"ac_[0-9a-f]{16}_\S+")

_MAX_ERROR = 500

_SCHEMA = """
CREATE TABLE IF NOT EXISTS pending_pushes (
    repo TEXT NOT NULL,
    branch TEXT NOT NULL,
    last_error TEXT NOT NULL,
    attempts INTEGER NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (repo, branch)
)
"""


def scrub(text: str) -> str:
    """Remove credentials from git output and cap its length."""
    text = _URL_CREDENTIALS.sub("://***@", text)
    text = _TOKEN.sub("ac_***", text)
    return text[:_MAX_ERROR]


def _open(db, *, create: bool) -> sqlite3.Connection | None:
    path = Path(db)
    if not path.exists():
        if not create:
            return None
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=5)
    conn.row_factory = sqlite3.Row
    if create:
        conn.execute(_SCHEMA)
        conn.commit()
    return conn


def record_failure(db, repo: str, branch: str, error: str) -> None:
    """Record or bump a pending push failure."""
    conn = _open(db, create=True)
    assert conn is not None
    now = datetime.now(timezone.utc).isoformat()
    try:
        conn.execute(
            "INSERT INTO pending_pushes "
            "(repo, branch, last_error, attempts, updated_at) VALUES (?, ?, ?, 1, ?) "
            "ON CONFLICT(repo, branch) DO UPDATE SET "
            "last_error = excluded.last_error, "
            "attempts = pending_pushes.attempts + 1, "
            "updated_at = excluded.updated_at",
            (repo, branch, scrub(error), now),
        )
        conn.commit()
    finally:
        conn.close()


def clear(db, repo: str, branch: str) -> bool:
    """Remove a pending push, returning whether a row was deleted."""
    conn = _open(db, create=False)
    if conn is None:
        return False
    try:
        try:
            cursor = conn.execute(
                "DELETE FROM pending_pushes WHERE repo = ? AND branch = ?",
                (repo, branch),
            )
            conn.commit()
        except sqlite3.OperationalError:
            return False
        return cursor.rowcount > 0
    finally:
        conn.close()


def pending(db, repo: str) -> list[dict]:
    """Return pending pushes for ``repo`` sorted by branch."""
    conn = _open(db, create=False)
    if conn is None:
        return []
    try:
        try:
            rows = conn.execute(
                "SELECT branch, last_error, attempts, updated_at "
                "FROM pending_pushes WHERE repo = ? ORDER BY branch",
                (repo,),
            ).fetchall()
        except sqlite3.OperationalError:
            return []
    finally:
        conn.close()
    return [dict(row) for row in rows]


def _branch_exists(repo_path, branch: str) -> bool:
    proc = subprocess.run(
        ["git", "-C", str(repo_path), "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return proc.returncode == 0


def retry(repo_path, db, repo: str) -> list[dict]:
    """Push every pending branch's current tip, clearing or bumping it."""
    results: list[dict] = []
    for row in pending(db, repo):
        branch = row["branch"]
        if not _branch_exists(repo_path, branch):
            clear(db, repo, branch)
            results.append({"branch": branch, "status": "gone", "error": None})
            continue
        try:
            push_branch(repo_path, branch)
        except (UpstreamError, ValueError) as exc:
            message = scrub(str(exc))
            record_failure(db, repo, branch, message)
            results.append({"branch": branch, "status": "failed", "error": message})
            continue
        clear(db, repo, branch)
        results.append({"branch": branch, "status": "pushed", "error": None})
    return results
