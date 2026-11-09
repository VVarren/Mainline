"""LLM-backed review summaries with a SQLite cache."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import anthropic

DEFAULT_MODEL = "claude-opus-5-5"
DIFF_LIMIT = 100_000
FALLBACK_BETA = "server-side-fallback-2026-07-01"

SYSTEM_PROMPT = (
    "You are reviewing a code change made by an AI agent. Write a short summary "
    "of what the change actually does in 1-3 plain sentences. Then list specific "
    "places where the agent's description claims something the diff does not do, "
    "or where the diff does something important the description does not mention. "
    "Write one short sentence per mismatch, and return an empty list when there "
    "are none."
)

SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "mismatches": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["summary", "mismatches"],
    "additionalProperties": False,
}

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS llm_reviews (
    repo TEXT NOT NULL,
    branch TEXT NOT NULL,
    sha TEXT NOT NULL,
    summary TEXT NOT NULL,
    mismatches TEXT NOT NULL,
    model TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (repo, branch, sha)
)
"""


class LLMReviewError(Exception):
    """Raised when a review cannot be produced or parsed."""


@dataclass
class LLMReview:
    summary: str
    mismatches: list[str]
    model: str


class ClaudeReviewer:
    """Review changes with the Anthropic SDK."""

    def __init__(
        self,
        client=None,
        model: str = DEFAULT_MODEL,
        diff_limit: int = DIFF_LIMIT,
    ) -> None:
        if client is None:
            try:
                client = anthropic.Anthropic()
            except anthropic.AnthropicError as exc:
                raise LLMReviewError(
                    "could not create an Anthropic client; set ANTHROPIC_API_KEY"
                ) from exc
        self.client = client
        self.model = model
        self.diff_limit = diff_limit

    def review(self, description: str, diff: str) -> LLMReview:
        truncated = len(diff) > self.diff_limit
        if truncated:
            user_text = (
                f"<description>{description}</description>\n"
                f'<diff truncated="true">{diff[: self.diff_limit]}</diff>\n'
                "The diff was truncated because it exceeded the size limit."
            )
        else:
            user_text = (
                f"<description>{description}</description>\n"
                f"<diff>{diff}</diff>"
            )

        try:
            response = self.client.beta.messages.create(
                model=self.model,
                max_tokens=16000,
                betas=[FALLBACK_BETA],
                fallbacks="default",
                system=SYSTEM_PROMPT,
                output_config={
                    "effort": "medium",
                    "format": {"type": "json_schema", "schema": SCHEMA},
                },
                messages=[{"role": "user", "content": user_text}],
            )
        except anthropic.AnthropicError as exc:
            raise LLMReviewError(f"Anthropic request failed: {exc}") from exc

        if response.stop_reason == "refusal":
            raise LLMReviewError("the model refused to review this change")
        if response.stop_reason == "max_tokens":
            raise LLMReviewError("the model response was cut off at max_tokens")

        text = None
        for block in response.content:
            if getattr(block, "type", None) == "text":
                text = block.text
                break
        if text is None:
            raise LLMReviewError("the model returned no text block")

        try:
            data = json.loads(text)
        except (TypeError, ValueError) as exc:
            raise LLMReviewError("the model returned invalid JSON") from exc

        if not isinstance(data, dict):
            raise LLMReviewError("the model response must be a JSON object")
        summary = data.get("summary")
        mismatches = data.get("mismatches")
        if not isinstance(summary, str) or not summary:
            raise LLMReviewError("the model response has no summary")
        if not isinstance(mismatches, list) or not all(
            isinstance(item, str) for item in mismatches
        ):
            raise LLMReviewError("the model response has invalid mismatches")

        return LLMReview(summary, mismatches, model=response.model)


class FakeReviewer:
    """Deterministic reviewer for tests."""

    def __init__(self, result=None, error=None) -> None:
        self.result = result
        self.error = error
        self.calls: list[tuple[str, str]] = []

    def review(self, description: str, diff: str) -> LLMReview:
        self.calls.append((description, diff))
        if self.error is not None:
            raise self.error
        if self.result is not None:
            return self.result
        return LLMReview("fake summary", [], "fake")


def _open(db: str | Path, *, create: bool) -> sqlite3.Connection | None:
    path = Path(db)
    if not path.exists():
        if not create:
            return None
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=5)
    conn.row_factory = sqlite3.Row
    if create:
        conn.execute(_SCHEMA_SQL)
        conn.commit()
    return conn


def cached(db: str | Path, *, repo: str, branch: str, sha: str) -> LLMReview | None:
    """Return a cached review, or ``None`` without creating anything."""
    conn = _open(db, create=False)
    if conn is None:
        return None
    try:
        try:
            row = conn.execute(
                "SELECT summary, mismatches, model FROM llm_reviews "
                "WHERE repo = ? AND branch = ? AND sha = ?",
                (repo, branch, sha),
            ).fetchone()
        except sqlite3.OperationalError:
            return None
    finally:
        conn.close()
    if row is None:
        return None
    return LLMReview(row["summary"], json.loads(row["mismatches"]), row["model"])


def review_and_cache(
    db: str | Path,
    reviewer,
    *,
    repo: str,
    branch: str,
    sha: str,
    description: str,
    diff: str,
    refresh: bool = False,
) -> LLMReview:
    """Return a cached review, or run the reviewer and store its result."""
    if not refresh:
        existing = cached(db, repo=repo, branch=branch, sha=sha)
        if existing is not None:
            return existing

    result = reviewer.review(description, diff)

    conn = _open(db, create=True)
    assert conn is not None
    try:
        conn.execute(
            "INSERT OR REPLACE INTO llm_reviews "
            "(repo, branch, sha, summary, mismatches, model, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                repo,
                branch,
                sha,
                result.summary,
                json.dumps(result.mismatches),
                result.model,
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return result
