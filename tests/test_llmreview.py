import json
import sqlite3
from types import SimpleNamespace

import anthropic
import pytest

from agentcommit import llmreview
from agentcommit.llmreview import (DEFAULT_MODEL, FALLBACK_BETA, SCHEMA, ClaudeReviewer, FakeReviewer,
                                   LLMReview, LLMReviewError, cached, review_and_cache)

S1 = "1" * 40
S2 = "2" * 40


class FakeClient:
    """Stands in for anthropic.Anthropic(); records beta.messages.create calls."""

    def __init__(self, text=None, stop_reason="end_turn", model="claude-opus-5-5", error=None, content=None):
        self.calls = []
        self._text, self._stop, self._model, self._error, self._content = text, stop_reason, model, error, content
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        if self._error:
            raise self._error
        content = self._content if self._content is not None else [SimpleNamespace(type="text", text=self._text)]
        return SimpleNamespace(stop_reason=self._stop, model=self._model, content=content)


GOOD = json.dumps({"summary": "Adds login.", "mismatches": ["Claims tests were added; none were."]})


# --- request shape ---

def test_request_shape():
    client = FakeClient(GOOD)
    r = ClaudeReviewer(client=client).review("Fix login bug", "diff --git a/x b/x\n+line\n")
    assert r == LLMReview("Adds login.", ["Claims tests were added; none were."], "claude-opus-5-5")
    assert len(client.calls) == 1
    kw = client.calls[0]
    assert kw["model"] == DEFAULT_MODEL == "claude-opus-5-5"
    assert kw["max_tokens"] == 16000
    assert kw["betas"] == [FALLBACK_BETA] and kw["fallbacks"] == "default"
    assert kw["output_config"] == {"effort": "medium", "format": {"type": "json_schema", "schema": SCHEMA}}
    assert isinstance(kw["system"], str) and kw["system"]
    assert "tool_choice" not in kw
    msgs = kw["messages"]
    assert len(msgs) == 1 and msgs[0]["role"] == "user"
    text = msgs[0]["content"]
    assert "<description>Fix login bug</description>" in text
    assert "<diff>diff --git a/x b/x\n+line\n</diff>" in text


def test_schema():
    assert SCHEMA["required"] == ["summary", "mismatches"]
    assert SCHEMA["additionalProperties"] is False


def test_custom_model():
    client = FakeClient(GOOD, model="claude-sonnet-5-5")
    r = ClaudeReviewer(client=client, model="claude-sonnet-5-5").review("d", "x")
    assert client.calls[0]["model"] == "claude-sonnet-5-5"
    assert r.model == "claude-sonnet-5-5"


def test_model_from_response_on_fallback():
    r = ClaudeReviewer(client=FakeClient(GOOD, model="claude-opus-5")).review("d", "x")
    assert r.model == "claude-opus-5"


def test_diff_truncated():
    client = FakeClient(GOOD)
    ClaudeReviewer(client=client, diff_limit=10).review("d", "0123456789ABCDEFGHIJ")
    text = client.calls[0]["messages"][0]["content"]
    assert '<diff truncated="true">0123456789</diff>' in text
    assert "ABCDEFGHIJ" not in text
    assert "cut" in text.lower() or "truncat" in text.lower()


def test_short_diff_not_marked():
    client = FakeClient(GOOD)
    ClaudeReviewer(client=client, diff_limit=10).review("d", "0123456789")
    assert 'truncated="true"' not in client.calls[0]["messages"][0]["content"]


def test_only_description_and_diff_sent():
    client = FakeClient(GOOD)
    ClaudeReviewer(client=client).review("desc", "diff")
    text = client.calls[0]["messages"][0]["content"]
    assert "transcript" not in text.lower()


def test_empty_mismatches():
    r = ClaudeReviewer(client=FakeClient(json.dumps({"summary": "ok", "mismatches": []}))).review("d", "x")
    assert r.mismatches == []


# --- errors ---

@pytest.mark.parametrize("text", [
    "not json",
    json.dumps(["a"]),
    json.dumps({"summary": "", "mismatches": []}),
    json.dumps({"summary": 5, "mismatches": []}),
    json.dumps({"summary": "s", "mismatches": "x"}),
    json.dumps({"summary": "s", "mismatches": [1]}),
    json.dumps({"mismatches": []}),
])
def test_malformed_response(text):
    with pytest.raises(LLMReviewError):
        ClaudeReviewer(client=FakeClient(text)).review("d", "x")


def test_no_text_block():
    client = FakeClient(content=[SimpleNamespace(type="thinking", thinking="")])
    with pytest.raises(LLMReviewError):
        ClaudeReviewer(client=client).review("d", "x")


def test_refusal():
    with pytest.raises(LLMReviewError, match="(?i)refus|declin"):
        ClaudeReviewer(client=FakeClient(GOOD, stop_reason="refusal")).review("d", "x")


def test_max_tokens():
    with pytest.raises(LLMReviewError):
        ClaudeReviewer(client=FakeClient(GOOD, stop_reason="max_tokens")).review("d", "x")


def test_sdk_error_wrapped():
    with pytest.raises(LLMReviewError) as exc:
        ClaudeReviewer(client=FakeClient(error=anthropic.AnthropicError("boom"))).review("d", "x")
    assert isinstance(exc.value.__cause__, anthropic.AnthropicError)


def test_no_credentials(monkeypatch):
    def broken(*a, **k):
        raise anthropic.AnthropicError("no credentials")

    monkeypatch.setattr(anthropic, "Anthropic", broken)
    with pytest.raises(LLMReviewError, match="ANTHROPIC_API_KEY"):
        ClaudeReviewer()


# --- FakeReviewer ---

def test_fake_reviewer():
    f = FakeReviewer()
    assert f.review("d", "x") == LLMReview("fake summary", [], "fake")
    assert f.calls == [("d", "x")]
    custom = LLMReview("s", ["m"], "x")
    assert FakeReviewer(result=custom).review("a", "b") == custom
    with pytest.raises(LLMReviewError):
        FakeReviewer(error=LLMReviewError("nope")).review("a", "b")


# --- cache ---

@pytest.fixture
def db(tmp_path):
    return tmp_path / "data" / "server.db"


def rc(db, reviewer, sha=S1, **kw):
    return review_and_cache(db, reviewer, repo="myapp", branch="agent/a", sha=sha,
                            description="desc", diff="diff", **kw)


def test_cache_miss_then_hit(db):
    f = FakeReviewer(result=LLMReview("s", ["m1", "m2"], "claude-opus-5-5"))
    first = rc(db, f)
    second = rc(db, f)
    assert first == second == LLMReview("s", ["m1", "m2"], "claude-opus-5-5")
    assert f.calls == [("desc", "diff")]
    assert cached(db, repo="myapp", branch="agent/a", sha=S1) == first


def test_cache_keyed_by_sha(db):
    f = FakeReviewer()
    rc(db, f, sha=S1)
    rc(db, f, sha=S2)
    assert len(f.calls) == 2
    assert cached(db, repo="myapp", branch="agent/b", sha=S1) is None
    assert cached(db, repo="other", branch="agent/a", sha=S1) is None


def test_refresh(db):
    rc(db, FakeReviewer(result=LLMReview("old", [], "m")))
    new = rc(db, FakeReviewer(result=LLMReview("new", ["x"], "m")), refresh=True)
    assert new.summary == "new"
    assert cached(db, repo="myapp", branch="agent/a", sha=S1).summary == "new"


def test_error_not_cached(db):
    with pytest.raises(LLMReviewError):
        rc(db, FakeReviewer(error=LLMReviewError("boom")))
    assert cached(db, repo="myapp", branch="agent/a", sha=S1) is None


def test_cached_missing_db(db):
    assert cached(db, repo="myapp", branch="agent/a", sha=S1) is None
    assert not db.exists()


def test_cached_db_without_table(db):
    db.parent.mkdir(parents=True)
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE tokens (id TEXT)")
    conn.commit()
    conn.close()
    assert cached(db, repo="myapp", branch="agent/a", sha=S1) is None


def test_works_with_claude_reviewer(db):
    client = FakeClient(GOOD)
    r = rc(db, ClaudeReviewer(client=client))
    assert r.summary == "Adds login."
    rc(db, ClaudeReviewer(client=client))
    assert len(client.calls) == 1
