"""Process one merge-queue batch: build, test, and land it on the branch."""

from __future__ import annotations

import subprocess
from pathlib import Path

from . import mergequeue
from .batch import build_candidate
from .bisect import find_bad
from .gitwrite import update_branch


def _tip(repo: Path, branch: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", f"refs/heads/{branch}"],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        raise RuntimeError(f"unknown branch: {branch!r}")
    return proc.stdout.strip()


def _requeue(db, entries) -> list[str]:
    requeued: list[str] = []
    for entry in entries:
        current = mergequeue.get(db, entry.id)
        if current is not None and current.status == "testing":
            mergequeue.finish(db, entry.id, status="queued")
            requeued.append(entry.id)
    return requeued


def process_batch(
    repo_path,
    db,
    repo: str,
    ci,
    *,
    batch_size: int = 8,
    branch: str = "main",
    push_main: bool = False,
) -> dict:
    """Claim, test, and land one batch of queued entries."""
    from . import upstream

    repo_path = Path(repo_path)

    summary = {
        "processed": 0,
        "merged": [],
        "rejected": [],
        "flaky": [],
        "requeued": [],
        "main": None,
        "ci_runs": 0,
    }

    if push_main:
        if not upstream.has_origin(repo_path):
            raise upstream.UpstreamError("no origin remote")
        upstream.fetch(repo_path)
        summary["pushed"] = False
        summary["push_error"] = None

    entries = mergequeue.next_batch(db, repo, batch_size)
    if not entries:
        return summary

    summary["processed"] = len(entries)

    cache: dict[tuple, str | None] = {}
    build_conflicts: dict[tuple, list[str]] = {}
    latest: dict[tuple, object] = {}
    fail_log: dict[str, str] = {}
    runs = 0

    def test(subset) -> bool:
        nonlocal runs
        key = tuple(entry.id for entry in subset)
        if key not in cache:
            candidate = build_candidate(
                repo_path, base, [(entry.id, entry.sha) for entry in subset]
            )
            if candidate.conflicts or set(candidate.included) != set(key):
                cache[key] = None
                build_conflicts[key] = sorted(
                    {path for paths in candidate.conflicts.values() for path in paths}
                )
            else:
                cache[key] = candidate.sha
        if cache[key] is None:
            paths = build_conflicts.get(key) or []
            log = "merge conflict: " + ", ".join(paths) if paths else "merge conflict"
            if subset:
                fail_log[subset[-1].id] = log
            return False
        result = ci.run(repo_path, cache[key], changes=key)
        runs += 1
        latest[key] = result
        if not result.passed and subset:
            fail_log[subset[-1].id] = result.log
        return bool(result.passed)

    try:
        base = _tip(repo_path, branch)

        first = build_candidate(
            repo_path, base, [(entry.id, entry.sha) for entry in entries]
        )
        remaining = []
        for entry in entries:
            if entry.id in first.conflicts:
                paths = ", ".join(first.conflicts[entry.id])
                mergequeue.finish(
                    db, entry.id, status="rejected", log=f"merge conflict: {paths}"
                )
                summary["rejected"].append(entry.id)
            else:
                remaining.append(entry)

        result = find_bad(remaining, test)

        for entry in result.bad:
            mergequeue.finish(
                db,
                entry.id,
                status="rejected",
                log=fail_log.get(entry.id, "CI failed"),
            )
            summary["rejected"].append(entry.id)

        good = list(result.good)
        if good:
            key = tuple(entry.id for entry in good)
            good_result = latest.get(key)
            if good_result is None or not good_result.passed:
                if not test(good):
                    summary["requeued"] = _requeue(db, good)
                    return summary
                good_result = latest[key]

            final = cache[key]
            if push_main:
                try:
                    upstream.push_main(repo_path, final, branch)
                except upstream.UpstreamError as exc:
                    summary["requeued"] = _requeue(db, good)
                    summary["pushed"] = False
                    summary["push_error"] = str(exc)
                    return summary
                if not update_branch(repo_path, branch, final, base):
                    try:
                        upstream.fetch(repo_path)
                    except upstream.UpstreamError:
                        pass
            else:
                if not update_branch(repo_path, branch, final, base):
                    summary["requeued"] = _requeue(db, good)
                    return summary

            flaky_ids = {entry.id for entry in result.flaky}
            for entry in good:
                mergequeue.finish(
                    db,
                    entry.id,
                    status="merged",
                    log="CI passed",
                    merged_sha=final,
                    flaky=entry.id in flaky_ids,
                )
                summary["merged"].append(entry.id)
                if entry.id in flaky_ids:
                    summary["flaky"].append(entry.id)
            summary["main"] = final
            if push_main:
                summary["pushed"] = True
                summary["push_error"] = None

        return summary
    except Exception:
        summary["requeued"] = _requeue(db, entries)
        raise
    finally:
        summary["ci_runs"] = runs
