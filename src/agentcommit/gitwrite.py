"""Build commits from file operations without a working directory."""

from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path


class OpError(ValueError):
    """Raised when a requested file operation cannot be applied."""


def _validate_path(path: object) -> str:
    if not isinstance(path, str) or not path:
        raise OpError("path must be a non-empty string")
    if path.startswith("/"):
        raise OpError(f"absolute paths are not allowed: {path!r}")
    if path.endswith("/"):
        raise OpError(f"paths must not end with '/': {path!r}")
    if "\x00" in path or "\\" in path:
        raise OpError(f"path contains a forbidden character: {path!r}")
    for segment in path.split("/"):
        if segment == "":
            raise OpError(f"path contains an empty segment: {path!r}")
        if segment in (".", ".."):
            raise OpError(f"path contains a relative segment: {path!r}")
        if segment.lower() == ".git":
            raise OpError(f"path enters .git: {path!r}")
    return path


def _validate_op(op: object) -> tuple[str, str, str | None]:
    if not isinstance(op, dict):
        raise OpError(f"invalid op: {op!r}")
    if "write" in op:
        if set(op) != {"write", "content"}:
            raise OpError(f"write op must have only 'write' and 'content': {op!r}")
        content = op["content"]
        if not isinstance(content, str):
            raise OpError(f"write content must be a string: {op!r}")
        return "write", _validate_path(op["write"]), content
    if "delete" in op:
        if set(op) != {"delete"}:
            raise OpError(f"delete op must have only 'delete': {op!r}")
        return "delete", _validate_path(op["delete"]), None
    raise OpError(f"op must contain 'write' or 'delete': {op!r}")


def _run(
    repo: Path,
    args: list[str],
    env: dict[str, str],
    *,
    input: str | None = None,
) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        input=input,
    )
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"git {args[0]} failed"
        raise OpError(detail)
    return proc.stdout


def build_commit(
    repo: str | Path,
    base: str,
    ops: list[dict],
    message: str,
    author_name: str,
    author_email: str,
) -> str:
    """Build and return a new commit on top of ``base`` without moving refs."""
    repo = Path(repo)

    if not isinstance(message, str) or not message.strip():
        raise OpError("commit message must not be empty")
    if not isinstance(ops, list) or not ops:
        raise OpError("ops must be a non-empty list")
    if not isinstance(base, str) or not base or base.startswith("-"):
        raise OpError(f"invalid base revision: {base!r}")

    validated = [_validate_op(op) for op in ops]

    env = dict(os.environ)
    base_sha = _run(
        repo, ["rev-parse", "--verify", "--quiet", f"{base}^{{commit}}"], env
    ).strip()
    if not base_sha:
        raise OpError(f"unknown base revision: {base!r}")

    fd, index_name = tempfile.mkstemp(dir=repo, prefix="agentcommit-index-")
    os.close(fd)
    index_path = Path(index_name)
    env["GIT_INDEX_FILE"] = str(index_path)

    try:
        _run(repo, ["read-tree", base_sha], env)

        for kind, path, content in validated:
            if kind == "write":
                blob = _run(
                    repo, ["hash-object", "-w", "--stdin"], env, input=content
                ).strip()
                _run(
                    repo,
                    ["update-index", "--add", "--cacheinfo", f"100644,{blob},{path}"],
                    env,
                )
            else:
                listing = _run(repo, ["ls-files", "-z", "--stage", "--", path], env)
                present = any(
                    entry.partition("\t")[2] == path
                    for entry in listing.split("\0")
                    if entry
                )
                if not present:
                    raise OpError(f"cannot delete {path!r}: not a file at base")
                _run(
                    repo,
                    ["update-index", "--index-info"],
                    env,
                    input=f"0 {'0' * 40}\t{path}\n",
                )

        tree = _run(repo, ["write-tree"], env).strip()

        commit_env = dict(env)
        commit_env.update(
            GIT_AUTHOR_NAME=author_name,
            GIT_AUTHOR_EMAIL=author_email,
            GIT_COMMITTER_NAME=author_name,
            GIT_COMMITTER_EMAIL=author_email,
        )
        commit = _run(
            repo, ["commit-tree", tree, "-p", base_sha], commit_env, input=message
        ).strip()
        if not commit:
            raise OpError("git commit-tree produced no commit")
        return commit
    finally:
        try:
            index_path.unlink()
        except OSError:
            pass
