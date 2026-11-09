"""Scoped, short-lived API tokens stored as hashes in SQLite."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import gitwrite
from .gitwrite import OpError

_REPO_NAME = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]*")
_SAFE_VALUE = re.compile(r"[A-Za-z0-9._:@/+-]+")
_TOKEN_ID = re.compile(r"[0-9a-f]{16}")
_ACTIONS = {"read", "commit", "review"}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tokens (
    id TEXT PRIMARY KEY,
    secret_hash TEXT NOT NULL,
    repo TEXT NOT NULL,
    branches TEXT NOT NULL,
    paths TEXT NOT NULL,
    actions TEXT NOT NULL,
    session_id TEXT,
    label TEXT,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    revoked_at TEXT
)
"""


class TokenError(Exception):
    """Raised when a token cannot be verified."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass
class Token:
    id: str
    repo: str
    branches: list[str]
    paths: list[str]
    actions: list[str]
    session_id: str | None
    label: str | None
    created_at: datetime
    expires_at: datetime
    revoked_at: datetime | None


def _connect(db: str | Path, *, create: bool) -> sqlite3.Connection | None:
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


def _row_to_token(row: sqlite3.Row) -> Token:
    return Token(
        id=row["id"],
        repo=row["repo"],
        branches=json.loads(row["branches"]),
        paths=json.loads(row["paths"]),
        actions=json.loads(row["actions"]),
        session_id=row["session_id"],
        label=row["label"],
        created_at=datetime.fromisoformat(row["created_at"]),
        expires_at=datetime.fromisoformat(row["expires_at"]),
        revoked_at=(
            datetime.fromisoformat(row["revoked_at"]) if row["revoked_at"] else None
        ),
    )


def _validate_repo(repo: object) -> str:
    if repo != "*" and (
        not isinstance(repo, str) or _REPO_NAME.fullmatch(repo) is None
    ):
        raise ValueError(f"invalid repo: {repo!r}")
    return repo


def _validate_branches(branches: object) -> list[str]:
    if not isinstance(branches, list) or not branches:
        raise ValueError("branches must be a non-empty list")
    for pattern in branches:
        if not isinstance(pattern, str) or not pattern:
            raise ValueError(f"invalid branch pattern: {pattern!r}")
        if any(ch.isspace() for ch in pattern):
            raise ValueError(f"invalid branch pattern: {pattern!r}")
        if "*" in pattern and (not pattern.endswith("*") or pattern.count("*") != 1):
            raise ValueError(f"invalid branch pattern: {pattern!r}")
    return list(branches)


def _validate_paths(paths: object) -> list[str]:
    if not isinstance(paths, list):
        raise ValueError("paths must be a list")
    cleaned: list[str] = []
    for path in paths:
        if not isinstance(path, str):
            raise ValueError(f"invalid path: {path!r}")
        stripped = path[:-1] if path.endswith("/") else path
        try:
            cleaned.append(gitwrite._validate_path(stripped))
        except OpError as exc:
            raise ValueError(str(exc)) from exc
    return cleaned


def _validate_actions(actions: object) -> list[str]:
    if not isinstance(actions, list) or not actions:
        raise ValueError("actions must be a non-empty list")
    for action in actions:
        if not isinstance(action, str) or action not in _ACTIONS:
            raise ValueError(f"invalid action: {action!r}")
    return sorted(set(actions))


def _validate_session_id(session_id: object) -> str | None:
    if session_id is None:
        return None
    if not isinstance(session_id, str) or _SAFE_VALUE.fullmatch(session_id) is None:
        raise ValueError(f"invalid session_id: {session_id!r}")
    return session_id


def _validate_label(label: object) -> str | None:
    if label is None:
        return None
    if not isinstance(label, str) or len(label) > 200:
        raise ValueError(f"invalid label: {label!r}")
    return label


def _validate_ttl(ttl_seconds: object) -> int:
    if (
        not isinstance(ttl_seconds, int)
        or isinstance(ttl_seconds, bool)
        or ttl_seconds <= 0
    ):
        raise ValueError(f"invalid ttl_seconds: {ttl_seconds!r}")
    return ttl_seconds


def create_token(
    db: str | Path,
    *,
    repo: str,
    branches: list[str],
    paths: list[str],
    actions: list[str],
    session_id: str | None = None,
    label: str | None = None,
    ttl_seconds: int = 3600,
    now: datetime | None = None,
) -> tuple[Token, str]:
    """Create a token, returning its record and the only copy of its secret."""
    repo = _validate_repo(repo)
    branches = _validate_branches(branches)
    paths = _validate_paths(paths)
    actions = _validate_actions(actions)
    session_id = _validate_session_id(session_id)
    label = _validate_label(label)
    ttl_seconds = _validate_ttl(ttl_seconds)

    if now is None:
        now = datetime.now(timezone.utc)
    expires_at = now + timedelta(seconds=ttl_seconds)

    token_id = secrets.token_hex(8)
    secret = secrets.token_urlsafe(32)
    secret_hash = hashlib.sha256(secret.encode("utf-8")).hexdigest()
    token_string = f"ac_{token_id}_{secret}"

    token = Token(
        id=token_id,
        repo=repo,
        branches=branches,
        paths=paths,
        actions=actions,
        session_id=session_id,
        label=label,
        created_at=now,
        expires_at=expires_at,
        revoked_at=None,
    )

    conn = _connect(db, create=True)
    assert conn is not None
    try:
        conn.execute(
            "INSERT INTO tokens (id, secret_hash, repo, branches, paths, actions, "
            "session_id, label, created_at, expires_at, revoked_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
            (
                token.id,
                secret_hash,
                token.repo,
                json.dumps(token.branches),
                json.dumps(token.paths),
                json.dumps(token.actions),
                token.session_id,
                token.label,
                token.created_at.isoformat(),
                token.expires_at.isoformat(),
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return token, token_string


def verify_token(
    db: str | Path, token_string: str, now: datetime | None = None
) -> Token:
    """Verify a token string and return its record."""
    if not isinstance(token_string, str):
        raise TokenError("malformed")
    parts = token_string.split("_", 2)
    if len(parts) != 3:
        raise TokenError("malformed")
    prefix, token_id, secret = parts
    if prefix != "ac" or _TOKEN_ID.fullmatch(token_id) is None or not secret:
        raise TokenError("malformed")

    conn = _connect(db, create=False)
    if conn is None:
        raise TokenError("unknown")
    try:
        try:
            row = conn.execute(
                "SELECT * FROM tokens WHERE id = ?", (token_id,)
            ).fetchone()
        except sqlite3.OperationalError:
            raise TokenError("unknown") from None
    finally:
        conn.close()

    if row is None:
        raise TokenError("unknown")

    secret_hash = hashlib.sha256(secret.encode("utf-8")).hexdigest()
    if not hmac.compare_digest(secret_hash, row["secret_hash"]):
        raise TokenError("unknown")

    token = _row_to_token(row)
    if token.revoked_at is not None:
        raise TokenError("revoked")
    if now is None:
        now = datetime.now(timezone.utc)
    if now >= token.expires_at:
        raise TokenError("expired")
    return token


def revoke_token(
    db: str | Path, token_id: str, now: datetime | None = None
) -> bool:
    """Revoke ``token_id`` if it exists and is not already revoked."""
    conn = _connect(db, create=False)
    if conn is None:
        return False
    if now is None:
        now = datetime.now(timezone.utc)
    try:
        try:
            cursor = conn.execute(
                "UPDATE tokens SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
                (now.isoformat(), token_id),
            )
            conn.commit()
        except sqlite3.OperationalError:
            return False
        return cursor.rowcount > 0
    finally:
        conn.close()


def list_tokens(db: str | Path) -> list[Token]:
    """Return every token record, newest metadata only, ordered by creation."""
    conn = _connect(db, create=False)
    if conn is None:
        return []
    try:
        try:
            rows = conn.execute(
                "SELECT * FROM tokens ORDER BY created_at, id"
            ).fetchall()
        except sqlite3.OperationalError:
            return []
    finally:
        conn.close()
    return [_row_to_token(row) for row in rows]
