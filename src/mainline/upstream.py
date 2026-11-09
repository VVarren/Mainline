"""Mirror and sync helpers for upstream git repositories."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

_NAME = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]*")


class UpstreamError(Exception):
    """Raised when an upstream git operation fails."""


class PushRejected(UpstreamError):
    """Raised when the upstream branch moved and the push was rejected."""


def _git(repo: str | Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def ensure_mirror(repos_root: str | Path, name: str, remote_url: str) -> Path:
    """Clone ``remote_url`` into ``<repos_root>/<name>.git`` if missing."""
    if not isinstance(name, str) or _NAME.fullmatch(name) is None:
        raise ValueError(f"invalid repository name: {name!r}")

    path = Path(repos_root) / f"{name}.git"
    if path.exists():
        return path

    Path(repos_root).mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        ["git", "clone", "--bare", "--", str(remote_url), str(path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if proc.returncode != 0:
        shutil.rmtree(path, ignore_errors=True)
        detail = proc.stderr.strip() or "git clone failed"
        raise UpstreamError(detail)
    return path


def fetch(repo: str | Path) -> None:
    """Update local branches from origin without touching ``agent/*``."""
    proc = _git(
        repo,
        ["fetch", "origin", "+refs/heads/*:refs/heads/*", "^refs/heads/agent/*"],
    )
    if proc.returncode != 0:
        raise UpstreamError(proc.stderr.strip() or "git fetch failed")


def push_branch(repo: str | Path, branch: str) -> None:
    """Push an ``agent/*`` branch to origin."""
    if (
        not isinstance(branch, str)
        or not branch.startswith("agent/")
        or len(branch) <= len("agent/")
    ):
        raise ValueError(f"only agent/* branches can be pushed: {branch!r}")

    proc = _git(repo, ["push", "origin", f"refs/heads/{branch}:refs/heads/{branch}"])
    if proc.returncode != 0:
        raise UpstreamError(proc.stderr.strip() or "git push failed")


def has_origin(repo: str | Path) -> bool:
    """Return True when ``repo`` has an ``origin`` remote."""
    return _git(repo, ["remote", "get-url", "origin"]).returncode == 0


_SHA40 = re.compile(r"[0-9a-f]{40}")


def push_main(repo: str | Path, sha: str, branch: str = "main") -> None:
    """Push ``sha`` to ``origin``'s ``branch`` without ever forcing."""
    if not isinstance(sha, str) or _SHA40.fullmatch(sha) is None:
        raise ValueError(f"invalid sha: {sha!r}")
    if (
        not isinstance(branch, str)
        or not branch
        or branch.startswith("-")
    ):
        raise ValueError(f"invalid branch: {branch!r}")

    proc = _git(repo, ["push", "origin", f"{sha}:refs/heads/{branch}"])
    if proc.returncode == 0:
        return
    output = f"{proc.stdout}\n{proc.stderr}".lower()
    if any(marker in output for marker in ("rejected", "non-fast-forward", "fetch first")):
        raise PushRejected(proc.stderr.strip() or "push rejected")
    raise UpstreamError(proc.stderr.strip() or "git push failed")
