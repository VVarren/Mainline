"""Collect review information for agent branches."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from . import mergequeue
from .policy import Policy, approve, auto_approvable


@dataclass
class ReviewCommit:
    sha: str
    subject: str
    body: str
    session_ids: list[str] = field(default_factory=list)
    models: list[str] = field(default_factory=list)
    tests: list[str] = field(default_factory=list)


@dataclass
class ReviewFile:
    path: str
    added: int
    removed: int
    binary: bool


@dataclass
class ReviewItem:
    branch: str
    sha: str
    merge_base: str
    commits: list[ReviewCommit]
    files: list[ReviewFile]
    lines_added: int
    lines_removed: int
    queue_status: str | None


def _run(repo: Path, args: list[str], *, replace: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace" if replace else "strict",
    )


def _resolve(repo: Path, rev: str) -> str | None:
    if not isinstance(rev, str) or not rev or rev.startswith("-"):
        return None
    proc = _run(repo, ["rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"])
    sha = proc.stdout.strip()
    if proc.returncode != 0 or not sha:
        return None
    return sha


def _trailer_values(field: str) -> list[str]:
    return [line for line in field.strip().splitlines() if line]


def _commits(repo: Path, merge_base: str, sha: str) -> list[ReviewCommit]:
    listing = _run(repo, ["rev-list", "--reverse", f"{merge_base}..{sha}"])
    commits: list[ReviewCommit] = []
    for commit_sha in listing.stdout.split():
        fmt = (
            "%s%x00%b%x00"
            "%(trailers:key=Session-Id,valueonly)%x00"
            "%(trailers:key=Agent-Model,valueonly)%x00"
            "%(trailers:key=Tests,valueonly)"
        )
        proc = _run(repo, ["show", "-s", f"--format={fmt}", commit_sha])
        parts = proc.stdout.split("\0")
        parts += [""] * (5 - len(parts))
        commits.append(
            ReviewCommit(
                sha=commit_sha,
                subject=parts[0].strip(),
                body=parts[1].strip(),
                session_ids=_trailer_values(parts[2]),
                models=_trailer_values(parts[3]),
                tests=_trailer_values(parts[4]),
            )
        )
    return commits


def _files(repo: Path, merge_base: str, sha: str) -> list[ReviewFile]:
    proc = _run(repo, ["diff", "--numstat", "-z", "--no-renames", merge_base, sha])
    files: list[ReviewFile] = []
    for record in proc.stdout.split("\0"):
        if not record:
            continue
        added, _, rest = record.partition("\t")
        removed, _, path = rest.partition("\t")
        binary = added == "-" or removed == "-"
        files.append(
            ReviewFile(
                path=path,
                added=0 if binary else int(added),
                removed=0 if binary else int(removed),
                binary=binary,
            )
        )
    return sorted(files, key=lambda item: item.path)


def _queue_status(db, repo: str, branch: str) -> str | None:
    status = None
    for entry in mergequeue.list_entries(db, repo):
        if entry.branch == branch:
            status = entry.status
    return status


def get_item(
    repo_path, db, repo: str, branch: str, base: str = "main"
) -> ReviewItem | None:
    """Return review information for one agent branch, or ``None``."""
    repo_path = Path(repo_path)
    base_sha = _resolve(repo_path, base)
    if base_sha is None:
        raise ValueError(f"unknown base: {base!r}")

    if not isinstance(branch, str) or not branch.startswith("agent/"):
        return None
    sha = _resolve(repo_path, f"refs/heads/{branch}")
    if sha is None:
        return None

    merge_base = _run(repo_path, ["merge-base", base_sha, sha]).stdout.strip()
    if not merge_base:
        return None

    count = _run(
        repo_path, ["rev-list", "--count", f"{base_sha}..{sha}"]
    ).stdout.strip()
    if not count or int(count) == 0:
        return None

    commits = _commits(repo_path, merge_base, sha)
    files = _files(repo_path, merge_base, sha)
    return ReviewItem(
        branch=branch,
        sha=sha,
        merge_base=merge_base,
        commits=commits,
        files=files,
        lines_added=sum(item.added for item in files),
        lines_removed=sum(item.removed for item in files),
        queue_status=_queue_status(db, repo, branch),
    )


def list_items(repo_path, db, repo: str, base: str = "main") -> list[ReviewItem]:
    """Return review items for every agent branch with new commits."""
    repo_path = Path(repo_path)
    if _resolve(repo_path, base) is None:
        raise ValueError(f"unknown base: {base!r}")

    refs = _run(
        repo_path, ["for-each-ref", "--format=%(refname)", "refs/heads/agent/"]
    ).stdout.splitlines()
    items: list[ReviewItem] = []
    for ref in refs:
        if not ref.startswith("refs/heads/"):
            continue
        branch = ref[len("refs/heads/"):]
        item = get_item(repo_path, db, repo, branch, base=base)
        if item is not None:
            items.append(item)
    return sorted(items, key=lambda item: item.branch)


def sweep(repo_path, db, repo: str, policy: Policy | None = None) -> list[str]:
    """Queue every review item that policy says can be auto-approved."""
    if policy is None:
        policy = Policy()

    queued: list[str] = []
    entries = mergequeue.list_entries(db, repo)
    for item in list_items(repo_path, db, repo):
        tests = [test for commit in item.commits for test in commit.tests]
        paths = [file.path for file in item.files]
        if not auto_approvable(paths, tests, policy):
            continue

        already = any(
            entry.branch == item.branch
            and (entry.sha == item.sha or entry.status in ("queued", "testing"))
            for entry in entries
        )
        if already:
            continue

        approve(db, repo=repo, branch=item.branch, sha=item.sha, reviewer="policy:auto")
        session_id = next(
            (session for commit in item.commits for session in commit.session_ids),
            None,
        )
        mergequeue.enqueue(
            db,
            repo=repo,
            branch=item.branch,
            sha=item.sha,
            session_id=session_id,
        )
        queued.append(item.branch)
    return queued


def diff(repo_path, item: ReviewItem) -> str:
    """Return the unified diff from the item's merge base to its tip."""
    proc = _run(
        Path(repo_path),
        [
            "diff",
            "--no-color",
            "--no-ext-diff",
            "--no-renames",
            item.merge_base,
            item.sha,
        ],
        replace=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or "git diff failed")
    return proc.stdout
