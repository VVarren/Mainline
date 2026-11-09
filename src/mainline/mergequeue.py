"""Durable merge queue stored in SQLite."""

from __future__ import annotations

import re
import secrets
import sqlite3
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

STATUSES = ("queued", "testing", "merged", "rejected", "removed", "reverted")

_REPO_NAME = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]*")
_BRANCH = re.compile(r"[A-Za-z0-9._/-]+")
_SHA = re.compile(r"[0-9a-f]{40}")
_SAFE_VALUE = re.compile(r"[A-Za-z0-9._:@/+-]+")

_FINISH_STATUSES = ("merged", "rejected", "reverted", "queued")
_MAX_LOG = 20000

_SCHEMA = """
CREATE TABLE IF NOT EXISTS queue (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    repo TEXT NOT NULL,
    branch TEXT NOT NULL,
    sha TEXT NOT NULL,
    session_id TEXT,
    status TEXT NOT NULL,
    flaky INTEGER NOT NULL,
    log TEXT,
    merged_sha TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""


@dataclass
class QueueEntry:
    id: str
    repo: str
    branch: str
    sha: str
    session_id: str | None
    status: str
    flaky: bool
    log: str | None
    merged_sha: str | None
    created_at: datetime
    updated_at: datetime


def _validate_repo(repo: object) -> str:
    if not isinstance(repo, str) or _REPO_NAME.fullmatch(repo) is None:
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


def _validate_session_id(session_id: object) -> str | None:
    if session_id is None:
        return None
    if (
        not isinstance(session_id, str)
        or _SAFE_VALUE.fullmatch(session_id) is None
    ):
        raise ValueError(f"invalid session_id: {session_id!r}")
    return session_id


def _validate_status(status: object) -> str:
    if status not in STATUSES:
        raise ValueError(f"invalid status: {status!r}")
    return status


def _open(db: str | Path, *, create: bool) -> sqlite3.Connection | None:
    path = Path(db)
    if not path.exists():
        if not create:
            return None
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=5, isolation_level=None)
    conn.row_factory = sqlite3.Row
    if create:
        conn.execute(_SCHEMA)
    return conn


def _row_to_entry(row: sqlite3.Row) -> QueueEntry:
    return QueueEntry(
        id=row["id"],
        repo=row["repo"],
        branch=row["branch"],
        sha=row["sha"],
        session_id=row["session_id"],
        status=row["status"],
        flaky=bool(row["flaky"]),
        log=row["log"],
        merged_sha=row["merged_sha"],
        created_at=datetime.fromisoformat(row["created_at"]),
        updated_at=datetime.fromisoformat(row["updated_at"]),
    )


def enqueue(
    db: str | Path,
    *,
    repo: str,
    branch: str,
    sha: str,
    session_id: str | None = None,
) -> QueueEntry:
    """Add a branch to the queue unless it is already pending."""
    repo = _validate_repo(repo)
    branch = _validate_branch(branch)
    sha = _validate_sha(sha)
    session_id = _validate_session_id(session_id)

    conn = _open(db, create=True)
    assert conn is not None
    now = datetime.now(timezone.utc)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            duplicate = conn.execute(
                "SELECT 1 FROM queue WHERE repo = ? AND branch = ? "
                "AND status IN ('queued', 'testing') LIMIT 1",
                (repo, branch),
            ).fetchone()
            if duplicate is not None:
                raise ValueError(f"branch already queued: {branch!r}")

            entry = QueueEntry(
                id=secrets.token_hex(8),
                repo=repo,
                branch=branch,
                sha=sha,
                session_id=session_id,
                status="queued",
                flaky=False,
                log=None,
                merged_sha=None,
                created_at=now,
                updated_at=now,
            )
            conn.execute(
                "INSERT INTO queue (id, repo, branch, sha, session_id, status, "
                "flaky, log, merged_sha, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 0, NULL, NULL, ?, ?)",
                (
                    entry.id,
                    entry.repo,
                    entry.branch,
                    entry.sha,
                    entry.session_id,
                    entry.status,
                    entry.created_at.isoformat(),
                    entry.updated_at.isoformat(),
                ),
            )
            conn.execute("COMMIT")
            return entry
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def get(db: str | Path, entry_id: str) -> QueueEntry | None:
    """Return a queue entry by id, or ``None``."""
    conn = _open(db, create=False)
    if conn is None:
        return None
    try:
        try:
            row = conn.execute(
                "SELECT * FROM queue WHERE id = ?", (entry_id,)
            ).fetchone()
        except sqlite3.OperationalError:
            return None
    finally:
        conn.close()
    return _row_to_entry(row) if row is not None else None


def list_entries(
    db: str | Path, repo: str, status: str | None = None
) -> list[QueueEntry]:
    """Return entries for ``repo`` oldest first, optionally filtered by status."""
    if status is not None:
        _validate_status(status)

    conn = _open(db, create=False)
    if conn is None:
        return []
    try:
        try:
            if status is None:
                rows = conn.execute(
                    "SELECT * FROM queue WHERE repo = ? ORDER BY seq", (repo,)
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM queue WHERE repo = ? AND status = ? ORDER BY seq",
                    (repo, status),
                ).fetchall()
        except sqlite3.OperationalError:
            return []
    finally:
        conn.close()
    return [_row_to_entry(row) for row in rows]


def next_batch(db: str | Path, repo: str, size: int) -> list[QueueEntry]:
    """Atomically move the oldest ``size`` queued entries to testing."""
    if not isinstance(size, int) or isinstance(size, bool) or size < 1:
        raise ValueError(f"invalid size: {size!r}")

    conn = _open(db, create=False)
    if conn is None:
        return []
    now = datetime.now(timezone.utc)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            has_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'queue'"
            ).fetchone()
            if has_table is None:
                conn.execute("ROLLBACK")
                return []
            rows = conn.execute(
                "SELECT * FROM queue WHERE repo = ? AND status = 'queued' "
                "ORDER BY seq LIMIT ?",
                (repo, size),
            ).fetchall()
            entries = [_row_to_entry(row) for row in rows]
            for entry in entries:
                conn.execute(
                    "UPDATE queue SET status = 'testing', updated_at = ? WHERE id = ?",
                    (now.isoformat(), entry.id),
                )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()
    return [replace(entry, status="testing", updated_at=now) for entry in entries]


def finish(
    db: str | Path,
    entry_id: str,
    *,
    status: str,
    log: str | None = None,
    merged_sha: str | None = None,
    flaky: bool = False,
) -> QueueEntry:
    """Finish a queue entry with a final or requeued status."""
    if status not in _FINISH_STATUSES:
        raise ValueError(f"invalid status: {status!r}")
    if merged_sha is not None:
        merged_sha = _validate_sha(merged_sha)
    if log is not None and len(log) > _MAX_LOG:
        log = log[-_MAX_LOG:]

    conn = _open(db, create=False)
    if conn is None:
        raise KeyError(entry_id)
    now = datetime.now(timezone.utc)
    try:
        try:
            row = conn.execute(
                "SELECT * FROM queue WHERE id = ?", (entry_id,)
            ).fetchone()
        except sqlite3.OperationalError:
            raise KeyError(entry_id) from None
        if row is None:
            raise KeyError(entry_id)
        conn.execute(
            "UPDATE queue SET status = ?, log = ?, merged_sha = ?, flaky = ?, "
            "updated_at = ? WHERE id = ?",
            (status, log, merged_sha, 1 if flaky else 0, now.isoformat(), entry_id),
        )
        updated = conn.execute(
            "SELECT * FROM queue WHERE id = ?", (entry_id,)
        ).fetchone()
    finally:
        conn.close()
    return _row_to_entry(updated)


def remove(db: str | Path, entry_id: str) -> bool:
    """Mark a queued entry as removed."""
    conn = _open(db, create=False)
    if conn is None:
        return False
    now = datetime.now(timezone.utc)
    try:
        try:
            cursor = conn.execute(
                "UPDATE queue SET status = 'removed', updated_at = ? "
                "WHERE id = ? AND status = 'queued'",
                (now.isoformat(), entry_id),
            )
        except sqlite3.OperationalError:
            return False
        return cursor.rowcount > 0
    finally:
        conn.close()


def requeue_testing(db: str | Path, repo: str) -> int:
    """Move every testing entry in ``repo`` back to queued."""
    conn = _open(db, create=False)
    if conn is None:
        return 0
    now = datetime.now(timezone.utc)
    try:
        try:
            cursor = conn.execute(
                "UPDATE queue SET status = 'queued', updated_at = ? "
                "WHERE repo = ? AND status = 'testing'",
                (now.isoformat(), repo),
            )
        except sqlite3.OperationalError:
            return 0
        return cursor.rowcount
    finally:
        conn.close()


def recent(db: str | Path, repo: str, limit: int = 10) -> list[QueueEntry]:
    """Return recently updated entries for ``repo``, newest first."""
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100:
        raise ValueError(f"invalid limit: {limit!r}")

    conn = _open(db, create=False)
    if conn is None:
        return []
    try:
        try:
            rows = conn.execute(
                "SELECT * FROM queue WHERE repo = ? "
                "ORDER BY updated_at DESC, seq DESC LIMIT ?",
                (repo, limit),
            ).fetchall()
        except sqlite3.OperationalError:
            return []
    finally:
        conn.close()
    return [_row_to_entry(row) for row in rows]
