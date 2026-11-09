"""Append-only audit log for API requests.

The log lives in the server database. Only request metadata is stored: never
tokens, request bodies, or transcripts.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    token_id TEXT,
    session_id TEXT,
    repo TEXT,
    method TEXT NOT NULL,
    path TEXT NOT NULL,
    status INTEGER NOT NULL,
    detail TEXT
)
"""

_COLUMNS = ("id", "ts", "token_id", "session_id", "repo", "method", "path", "status", "detail")

_MAX_DETAIL = 500


def record(
    db: str | Path,
    *,
    method: str,
    path: str,
    status: int,
    token_id: str | None = None,
    session_id: str | None = None,
    repo: str | None = None,
    detail: str | None = None,
    now: datetime | None = None,
) -> None:
    """Append one audit entry to the log at ``db``."""
    db = Path(db)
    db.parent.mkdir(parents=True, exist_ok=True)

    ts = (now or datetime.now(timezone.utc)).isoformat()
    if "?" in path:
        path = path.split("?", 1)[0]
    if detail is not None and len(detail) > _MAX_DETAIL:
        detail = detail[:_MAX_DETAIL]

    conn = sqlite3.connect(str(db))
    try:
        conn.execute(_SCHEMA)
        conn.execute(
            """
            INSERT INTO audit (ts, token_id, session_id, repo, method, path, status, detail)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (ts, token_id, session_id, repo, method, path, status, detail),
        )
        conn.commit()
    finally:
        conn.close()


def recent(
    db: str | Path,
    limit: int = 50,
    token_id: str | None = None,
    repo: str | None = None,
) -> list[dict]:
    """Return the newest audit entries first, optionally filtered."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
        raise ValueError("limit must be an integer between 1 and 1000")

    db = Path(db)
    if not db.exists():
        return []

    query = f"SELECT {', '.join(_COLUMNS)} FROM audit"
    conditions = []
    params: list[object] = []
    if token_id is not None:
        conditions.append("token_id = ?")
        params.append(token_id)
    if repo is not None:
        conditions.append("repo = ?")
        params.append(repo)
    if conditions:
        query += " WHERE " + " AND ".join(conditions)
    query += " ORDER BY id DESC LIMIT ?"
    params.append(limit)

    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(query, params).fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            return []
        raise
    finally:
        conn.close()
    return [dict(row) for row in rows]
