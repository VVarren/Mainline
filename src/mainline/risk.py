"""Risk scoring for changes in the review inbox. Pure logic, no git or I/O."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class RiskConfig:
    sensitive_patterns: tuple = (
        "auth/",
        "security/",
        "infra/",
        "migrations/",
        "billing/",
        ".github/workflows/",
    )
    sensitive_points: int = 30
    large_lines: tuple = ((1000, 25), (300, 15), (100, 5))
    many_files: tuple = ((20, 10), (10, 5))
    no_tests_points: int = 15
    tests_failed_points: int = 20
    tests_not_run_points: int = 10
    rejected_points: int = 15
    reverted_points: int = 25
    overlap_points: int = 10


@dataclass
class RiskResult:
    score: int
    reasons: list[str]


def matches(path: str, pattern: str) -> bool:
    """Return True when ``path`` matches ``pattern`` by whole segments."""
    if pattern.endswith("/"):
        return ("/" + path).find("/" + pattern) != -1
    return path == pattern or path.endswith("/" + pattern)


def _segments(path: str) -> tuple[str, ...]:
    return tuple(path.split("/"))


def _is_docs(path: str) -> bool:
    segments = _segments(path)
    name = segments[-1]
    if name.endswith((".md", ".rst", ".txt")):
        return True
    return any(segment == "docs" for segment in segments[:-1])


def _is_test(path: str) -> bool:
    segments = _segments(path)
    name = segments[-1]
    if any(segment in ("tests", "test") for segment in segments[:-1]):
        return True
    if name.startswith("test_"):
        return True
    return any(marker in name for marker in ("_test.", ".test.", ".spec."))


def _is_code(path: str) -> bool:
    return not _is_docs(path) and not _is_test(path)


def score(
    files: list,
    *,
    tests_trailers=(),
    queue_status: str | None = None,
    overlapping_branches=(),
    config: RiskConfig | None = None,
) -> RiskResult:
    """Score ``files`` (path, added, removed) and explain the risk factors."""
    if config is None:
        config = RiskConfig()

    points = 0
    reasons: list[str] = []

    matching = [
        path
        for path, _, _ in files
        if any(matches(path, pattern) for pattern in config.sensitive_patterns)
    ]
    if matching:
        points += config.sensitive_points
        reasons.extend(f"touches sensitive path: {path}" for path in matching)

    total = sum(added + removed for _, added, removed in files)
    for threshold, value in config.large_lines:
        if total > threshold:
            points += value
            reasons.append(f"large change: {total} lines")
            break

    for threshold, value in config.many_files:
        if len(files) > threshold:
            points += value
            reasons.append(f"many files: {len(files)}")
            break

    if any(_is_code(path) for path, _, _ in files) and not any(
        _is_test(path) for path, _, _ in files
    ):
        points += config.no_tests_points
        reasons.append("code changed without test changes")

    trailers = list(tests_trailers)
    if "failed" in trailers:
        points += config.tests_failed_points
        reasons.append("agent reported tests failed")
    elif "not_run" in trailers:
        points += config.tests_not_run_points
        reasons.append("agent reported tests not run")

    if queue_status == "reverted":
        points += config.reverted_points
        reasons.append("previously reverted from main")
    elif queue_status == "rejected":
        points += config.rejected_points
        reasons.append("previously rejected by the merge queue")

    if overlapping_branches:
        points += config.overlap_points
        reasons.append(
            "overlaps with other agent branches: " + ", ".join(overlapping_branches)
        )

    return RiskResult(min(100, points), reasons)
