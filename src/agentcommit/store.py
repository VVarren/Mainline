"""SQLite storage for Claude Code session transcripts."""

from __future__ import annotations

import os
import sqlite3
import subprocess
from datetime import datetime, timezone
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    transcript TEXT NOT NULL,
    saved_at TEXT NOT NULL
)
"""


def open_store(path: str | Path) -> sqlite3.Connection:
    """Open (creating if needed) the provenance database at ``path``."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.execute(_SCHEMA)
    conn.commit()
    return conn


def save_session(store: sqlite3.Connection, session_id: str, transcript_text: str) -> None:
    """Insert or replace the transcript for ``session_id``."""
    saved_at = datetime.now(timezone.utc).isoformat()
    store.execute(
        """
        INSERT INTO sessions (session_id, transcript, saved_at)
        VALUES (?, ?, ?)
        ON CONFLICT(session_id) DO UPDATE SET
            transcript = excluded.transcript,
            saved_at = excluded.saved_at
        """,
        (session_id, transcript_text, saved_at),
    )
    store.commit()


def get_session(store: sqlite3.Connection, session_id: str) -> str | None:
    """Return the stored transcript for ``session_id``, or ``None``."""
    row = store.execute(
        "SELECT transcript FROM sessions WHERE session_id = ?",
        (session_id,),
    ).fetchone()
    return row[0] if row is not None else None


def db_path(cwd: str | Path) -> Path:
    """Return the provenance database path for ``cwd``.

    ``AGENTCOMMIT_DB`` overrides the location. Otherwise the database lives in
    ``.agentcommit/provenance.db`` at the git repository root, falling back to
    ``cwd`` when it is not inside a repository.
    """
    override = os.environ.get("AGENTCOMMIT_DB")
    if override:
        return Path(override)

    cwd = Path(cwd)
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            check=True,
        )
        root = Path(result.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        root = cwd
    return root / ".agentcommit" / "provenance.db"
