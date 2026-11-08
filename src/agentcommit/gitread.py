"""Read-only helpers for exploring a bare repository."""

from __future__ import annotations

import subprocess
from pathlib import Path

from . import gitwrite
from .gitwrite import OpError


class GitReadError(Exception):
    """Base class for repository read errors."""


class NotFound(GitReadError):
    """The revision or path does not exist."""


class BadRequest(GitReadError):
    """The request is unsafe or malformed."""


def _check_rev(rev: object) -> str:
    if not isinstance(rev, str) or not rev or rev.startswith("-"):
        raise BadRequest(f"invalid revision: {rev!r}")
    return rev


def _check_path(path: object, *, allow_root: bool = False) -> str:
    if allow_root and path == "":
        return ""
    if not isinstance(path, str) or not path:
        raise BadRequest("path must be a non-empty string")
    try:
        return gitwrite._validate_path(path)
    except OpError as exc:
        raise BadRequest(str(exc)) from exc


def _run_text(repo: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def resolve(repo: str | Path, rev: str) -> str:
    """Return the full commit SHA for a branch, tag, or revision."""
    rev = _check_rev(rev)
    proc = _run_text(Path(repo), ["rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"])
    sha = proc.stdout.strip()
    if proc.returncode != 0 or not sha:
        raise NotFound(f"unknown revision: {rev!r}")
    return sha


def list_tree(repo: str | Path, rev: str, path: str = "") -> list[dict]:
    """List the direct children of ``path`` at ``rev``."""
    repo = Path(repo)
    sha = resolve(repo, rev)
    path = _check_path(path, allow_root=True)

    tree = sha
    if path:
        proc = _run_text(repo, ["rev-parse", "--verify", "--quiet", f"{sha}:{path}"])
        object_sha = proc.stdout.strip()
        if proc.returncode != 0 or not object_sha:
            raise NotFound(f"path not found: {path!r}")
        kind = _run_text(repo, ["cat-file", "-t", object_sha])
        if kind.returncode != 0 or kind.stdout.strip() != "tree":
            raise NotFound(f"not a directory: {path!r}")
        tree = object_sha

    listing = _run_text(repo, ["ls-tree", "-l", "-z", tree])
    if listing.returncode != 0:
        raise NotFound(f"could not list tree at {rev!r}")

    entries: list[dict] = []
    for record in listing.stdout.split("\0"):
        if not record:
            continue
        meta, _, name = record.partition("\t")
        fields = meta.split()
        if len(fields) < 4:
            continue
        _mode, kind, _object, size = fields[:4]
        if kind not in ("blob", "tree"):
            continue
        entries.append(
            {
                "name": name,
                "path": f"{path}/{name}" if path else name,
                "type": kind,
                "size": int(size) if kind == "blob" else None,
            }
        )
    return entries


def read_file(repo: str | Path, rev: str, path: str) -> bytes:
    """Return the raw contents of ``path`` at ``rev``."""
    repo = Path(repo)
    sha = resolve(repo, rev)
    path = _check_path(path)

    proc = subprocess.run(
        ["git", "-C", str(repo), "cat-file", "blob", f"{sha}:{path}"],
        capture_output=True,
    )
    if proc.returncode != 0:
        raise NotFound(f"path not found: {path!r}")
    return proc.stdout


def diff(repo: str | Path, a: str, b: str) -> str:
    """Return a unified diff between two revisions."""
    repo = Path(repo)
    sha_a = resolve(repo, a)
    sha_b = resolve(repo, b)
    proc = subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "diff",
            "--no-color",
            "--no-ext-diff",
            sha_a,
            sha_b,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        raise GitReadError(proc.stderr.strip() or "git diff failed")
    return proc.stdout
