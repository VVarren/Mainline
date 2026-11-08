"""Advisory file and folder leases stored in SQLite."""

from __future__ import annotations

import re
import secrets
import sqlite3
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import gitwrite
from .gitwrite import OpError

_REPO_NAME = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]*")
_HOLDER = re.compile(r"[A-Za-z0-9._:@/+-]+")
_MODES = {"read", "write"}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS leases (
    id TEXT PRIMARY KEY,
    repo TEXT NOT NULL,
    path TEXT NOT NULL,
    mode TEXT NOT NULL,
    holder TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    released_at TEXT
)
"""


class LeaseError(Exception):
    """Raised when a lease operation cannot be completed."""


class LeaseConflict(LeaseError):
    """Raised when an active lease from another holder overlaps."""

    def __init__(self, conflicts: list[Lease]) -> None:
        super().__init__("lease conflict")
        self.conflicts = conflicts


@dataclass
class Lease:
    id: str
    repo: str
    path: str
    mode: str
    holder: str
    created_at: datetime
    expires_at: datetime
    released_at: datetime | None


def overlaps(a: str, b: str) -> bool:
    """Return True when two paths overlap by whole folder names."""
    if a == "" or b == "":
        return True
    if a == b:
        return True
    return a.startswith(b + "/") or b.startswith(a + "/")


def _validate_repo(repo: object) -> str:
    if not isinstance(repo, str) or _REPO_NAME.fullmatch(repo) is None:
        raise ValueError(f"invalid repo: {repo!r}")
    return repo


def _validate_path(path: object) -> str:
    if not isinstance(path, str):
        raise ValueError(f"invalid path: {path!r}")
    if path == "":
        return ""
    stripped = path[:-1] if path.endswith("/") else path
    try:
        return gitwrite._validate_path(stripped)
    except OpError as exc:
        raise ValueError(str(exc)) from exc


def _validate_mode(mode: object) -> str:
    if mode not in _MODES:
        raise ValueError(f"invalid mode: {mode!r}")
    return mode


def _validate_holder(holder: object) -> str:
    if not isinstance(holder, str) or _HOLDER.fullmatch(holder) is None:
        raise ValueError(f"invalid holder: {holder!r}")
    return holder


def _validate_ttl(ttl_seconds: object) -> int:
    if (
        not isinstance(ttl_seconds, int)
        or isinstance(ttl_seconds, bool)
        or not 1 <= ttl_seconds <= 3600
    ):
        raise ValueError(f"invalid ttl_seconds: {ttl_seconds!r}")
    return ttl_seconds


def _open(db: str | Path, *, create: bool) -> sqlite3.Connection | None:
    path = Path(db)
    if not path.exists():
        if not create:
            return None
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=5, isolation_level=None)
    conn.row_factory = sqlite3.Row
    return conn


def _row_to_lease(row: sqlite3.Row) -> Lease:
    return Lease(
        id=row["id"],
        repo=row["repo"],
        path=row["path"],
        mode=row["mode"],
        holder=row["holder"],
        created_at=datetime.fromisoformat(row["created_at"]),
        expires_at=datetime.fromisoformat(row["expires_at"]),
        released_at=(
            datetime.fromisoformat(row["released_at"]) if row["released_at"] else None
        ),
    )


def _sort_key(lease: Lease) -> tuple[datetime, str]:
    return (lease.created_at, lease.id)


def _is_active(lease: Lease, now: datetime) -> bool:
    return lease.released_at is None and now < lease.expires_at


def acquire(
    db: str | Path,
    *,
    repo: str,
    path: str,
    mode: str,
    holder: str,
    ttl_seconds: int = 600,
    now: datetime | None = None,
) -> Lease:
    """Acquire or renew a lease, serializing the check and write."""
    repo = _validate_repo(repo)
    path = _validate_path(path)
    mode = _validate_mode(mode)
    holder = _validate_holder(holder)
    ttl_seconds = _validate_ttl(ttl_seconds)
    if now is None:
        now = datetime.now(timezone.utc)
    expires_at = now + timedelta(seconds=ttl_seconds)

    conn = _open(db, create=True)
    assert conn is not None
    try:
        conn.execute(_SCHEMA)
        conn.execute("BEGIN IMMEDIATE")
        try:
            rows = conn.execute(
                "SELECT * FROM leases WHERE repo = ? AND released_at IS NULL",
                (repo,),
            ).fetchall()
            leases = [_row_to_lease(row) for row in rows]
            live = [lease for lease in leases if _is_active(lease, now)]

            own = next(
                (
                    lease
                    for lease in live
                    if lease.holder == holder and lease.path == path
                ),
                None,
            )
            effective = (
                "write"
                if mode == "write" or (own is not None and own.mode == "write")
                else "read"
            )

            clashes = [
                lease
                for lease in live
                if lease.holder != holder
                and overlaps(lease.path, path)
                and (
                    effective == "write"
                    or (lease.mode == "write" and lease.path == path)
                )
            ]
            if clashes:
                raise LeaseConflict(sorted(clashes, key=_sort_key))

            if own is not None:
                conn.execute(
                    "UPDATE leases SET expires_at = ?, mode = ? WHERE id = ?",
                    (expires_at.isoformat(), effective, own.id),
                )
                conn.execute("COMMIT")
                return replace(own, expires_at=expires_at, mode=effective)

            lease = Lease(
                id=secrets.token_hex(8),
                repo=repo,
                path=path,
                mode=effective,
                holder=holder,
                created_at=now,
                expires_at=expires_at,
                released_at=None,
            )
            conn.execute(
                "INSERT INTO leases (id, repo, path, mode, holder, created_at, "
                "expires_at, released_at) VALUES (?, ?, ?, ?, ?, ?, ?, NULL)",
                (
                    lease.id,
                    lease.repo,
                    lease.path,
                    lease.mode,
                    lease.holder,
                    lease.created_at.isoformat(),
                    lease.expires_at.isoformat(),
                ),
            )
            conn.execute("COMMIT")
            return lease
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def get(db: str | Path, lease_id: str) -> Lease | None:
    """Return a lease by id in any state, or ``None``."""
    conn = _open(db, create=False)
    if conn is None:
        return None
    try:
        try:
            row = conn.execute(
                "SELECT * FROM leases WHERE id = ?", (lease_id,)
            ).fetchone()
        except sqlite3.OperationalError:
            return None
    finally:
        conn.close()
    return _row_to_lease(row) if row is not None else None


def renew(
    db: str | Path,
    lease_id: str,
    holder: str,
    ttl_seconds: int = 600,
    now: datetime | None = None,
) -> Lease:
    """Extend an active lease owned by ``holder``."""
    _validate_holder(holder)
    ttl_seconds = _validate_ttl(ttl_seconds)
    if now is None:
        now = datetime.now(timezone.utc)

    conn = _open(db, create=False)
    if conn is None:
        raise LeaseError("unknown lease")
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            try:
                row = conn.execute(
                    "SELECT * FROM leases WHERE id = ?", (lease_id,)
                ).fetchone()
            except sqlite3.OperationalError:
                raise LeaseError("unknown lease") from None
            if row is None:
                raise LeaseError("unknown lease")
            lease = _row_to_lease(row)
            if lease.holder != holder or not _is_active(lease, now):
                raise LeaseError("lease is not active or not owned by holder")
            expires_at = now + timedelta(seconds=ttl_seconds)
            conn.execute(
                "UPDATE leases SET expires_at = ? WHERE id = ?",
                (expires_at.isoformat(), lease_id),
            )
            conn.execute("COMMIT")
            return replace(lease, expires_at=expires_at)
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def release(
    db: str | Path, lease_id: str, holder: str, now: datetime | None = None
) -> bool:
    """Release a lease owned by ``holder``, even if it has expired."""
    if now is None:
        now = datetime.now(timezone.utc)
    conn = _open(db, create=False)
    if conn is None:
        return False
    try:
        try:
            cursor = conn.execute(
                "UPDATE leases SET released_at = ? "
                "WHERE id = ? AND holder = ? AND released_at IS NULL",
                (now.isoformat(), lease_id, holder),
            )
        except sqlite3.OperationalError:
            return False
        return cursor.rowcount > 0
    finally:
        conn.close()


def _active_leases(
    db: str | Path, repo: str, now: datetime
) -> list[Lease]:
    conn = _open(db, create=False)
    if conn is None:
        return []
    try:
        try:
            rows = conn.execute(
                "SELECT * FROM leases WHERE repo = ? AND released_at IS NULL",
                (repo,),
            ).fetchall()
        except sqlite3.OperationalError:
            return []
    finally:
        conn.close()
    leases = [_row_to_lease(row) for row in rows]
    return [lease for lease in leases if _is_active(lease, now)]


def active(
    db: str | Path,
    repo: str,
    path: str | None = None,
    now: datetime | None = None,
) -> list[Lease]:
    """Return active leases in ``repo``, optionally overlapping ``path``."""
    if now is None:
        now = datetime.now(timezone.utc)
    leases = _active_leases(db, repo, now)
    if path is not None:
        leases = [lease for lease in leases if overlaps(lease.path, path)]
    return sorted(leases, key=_sort_key)


def conflicts(
    db: str | Path,
    repo: str,
    paths: list[str],
    holder: str,
    now: datetime | None = None,
) -> list[Lease]:
    """Return other holders' active write leases overlapping ``paths``."""
    if now is None:
        now = datetime.now(timezone.utc)
    leases = _active_leases(db, repo, now)
    found = [
        lease
        for lease in leases
        if lease.mode == "write"
        and lease.holder != holder
        and any(overlaps(lease.path, path) for path in paths)
    ]
    return sorted(found, key=_sort_key)
