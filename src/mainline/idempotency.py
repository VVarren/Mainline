"""Idempotency keys for the commit API, backed by SQLite."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS idempotency (
    repo TEXT NOT NULL,
    key TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    status_code INTEGER,
    response TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (repo, key)
)
"""


def _open(db: str | Path) -> sqlite3.Connection:
    path = Path(db)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=5)
    conn.execute(_SCHEMA)
    conn.commit()
    return conn


def request_hash(body: dict) -> str:
    """Return a stable hash of a request body."""
    encoded = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def begin(
    db: str | Path, repo: str, key: str, req_hash: str
) -> tuple[str, int | None, dict | None]:
    """Claim ``key`` for ``repo`` or report its current state.

    Returns ``("new", None, None)`` when this caller claimed the key,
    ``("in_progress", ...)`` while another request holds it, ``("mismatch", ...)``
    when it was used for a different body, and ``("replay", status, body)`` for
    a completed matching request.
    """
    conn = _open(db)
    try:
        created_at = datetime.now(timezone.utc).isoformat()
        try:
            conn.execute(
                "INSERT INTO idempotency (repo, key, request_hash, status_code, response, created_at) "
                "VALUES (?, ?, ?, NULL, NULL, ?)",
                (repo, key, req_hash, created_at),
            )
            conn.commit()
            return ("new", None, None)
        except sqlite3.IntegrityError:
            row = conn.execute(
                "SELECT request_hash, status_code, response FROM idempotency "
                "WHERE repo = ? AND key = ?",
                (repo, key),
            ).fetchone()

        if row is None:
            return ("in_progress", None, None)
        stored_hash, status_code, response = row
        if status_code is None:
            return ("in_progress", None, None)
        if stored_hash != req_hash:
            return ("mismatch", None, None)
        return ("replay", status_code, json.loads(response))
    finally:
        conn.close()


def finish(
    db: str | Path, repo: str, key: str, status_code: int, response: dict
) -> None:
    """Complete a pending key with its status code and JSON response."""
    conn = _open(db)
    try:
        conn.execute(
            "UPDATE idempotency SET status_code = ?, response = ? "
            "WHERE repo = ? AND key = ? AND status_code IS NULL",
            (status_code, json.dumps(response), repo, key),
        )
        conn.commit()
    finally:
        conn.close()


def abandon(db: str | Path, repo: str, key: str) -> None:
    """Delete ``key`` if it is still pending."""
    conn = _open(db)
    try:
        conn.execute(
            "DELETE FROM idempotency WHERE repo = ? AND key = ? AND status_code IS NULL",
            (repo, key),
        )
        conn.commit()
    finally:
        conn.close()
