import os
import subprocess

import pytest
from fastapi.testclient import TestClient

from agentcommit import mergequeue
from agentcommit.gitwrite import build_commit
from agentcommit.llmreview import FakeReviewer, LLMReview, LLMReviewError
from agentcommit.server import create_app
from agentcommit.store import open_store, save_session
from agentcommit.tokens import create_token

ENV_BASE = dict(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
SID = "session-auth"


def git(repo, *args):
    env = dict(os.environ)
    env.update(ENV_BASE, GIT_AUTHOR_NAME="S", GIT_AUTHOR_EMAIL="s@e.x",
               GIT_COMMITTER_NAME="S", GIT_COMMITTER_EMAIL="s@e.x")
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True, encoding="utf-8", env=env).stdout


def branch(bare, name, ops, message, base=None):
    parent = base or git(bare, "rev-parse", "main").strip()
    sha = build_commit(bare, parent, ops, message, "A", "a@e.x")
    git(bare, "update-ref", f"refs/heads/{name}", sha)
    return sha


@pytest.fixture
def env(tmp_path):
    w = tmp_path / "work"
    w.mkdir()
    git(w, "init", "-q", "-b", "main")
    (w / "README.md").write_text("hello\n")
    git(w, "add", ".")
    git(w, "commit", "-q", "-m", "seed")
    root = tmp_path / "repos"
    root.mkdir()
    bare = root / "myapp.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(w), str(bare)], check=True,
                   env={**os.environ, **ENV_BASE})
    shas = {
        # sensitive + code without tests -> 30 + 15 = 45
        "agent/auth": branch(bare, "agent/auth", [{"write": "src/auth/login.py", "content": "x = 1\n"}],
                             f"Fix login\n\nAlso adds tests.\n\nSession-Id: {SID}\nAgent-Model: m\nTests: passed\n"),
        # sensitive, with a test file -> 30, needs 2 approvals
        "agent/billing": branch(bare, "agent/billing", [{"write": "billing/pay.py", "content": "p\n"},
                                                        {"write": "tests/test_pay.py", "content": "t\n"}],
                                "Billing fix\n\nTests: passed\n"),
        # docs only with passing tests -> 0, auto-approvable
        "agent/docs": branch(bare, "agent/docs", [{"write": "README.md", "content": "hello world\n"}],
                             "Docs\n\nTests: passed\n"),
    }
    db = tmp_path / "data" / "server.db"
    conn = open_store(db)
    save_session(conn, SID, "".join(f"line{i}\n" for i in range(300)))
    conn.close()
    reviewer = FakeReviewer(result=LLMReview("Adds a login fix.", ["Claims tests; none added."], "claude-opus-5-5"))
    return {"root": root, "bare": bare, "db": db, "shas": shas, "reviewer": reviewer,
            "open": TestClient(create_app(root, db, reviewer=reviewer)),
            "auth": TestClient(create_app(root, db, reviewer=reviewer, require_auth=True))}


def tok(env, actions, label=None, **kw):
    args = dict(repo="myapp", branches=["agent/*"], paths=[], actions=actions, label=label)
    args.update(kw)
    t, s = create_token(env["db"], **args)
    return t, {"Authorization": f"Bearer {s}"}


def items(client, headers=None):
    r = client.get("/repos/myapp/reviews", headers=headers or {})
    assert r.status_code == 200, r.text
    return r.json()["items"]


# --- list ---

def test_list_sorted_by_risk(env):
    got = items(env["open"])
    assert [i["branch"] for i in got] == ["agent/auth", "agent/billing", "agent/docs"]
    assert [i["score"] for i in got] == [45, 30, 0]


def test_list_fields(env):
    auth, billing, docs = items(env["open"])
    assert set(auth) == {"branch", "sha", "score", "reasons", "file_count", "lines_added", "lines_removed",
                         "required_approvals", "approvals", "auto_approvable", "queue_status", "summary"}
    assert auth["sha"] == env["shas"]["agent/auth"]
    assert "touches sensitive path: src/auth/login.py" in auth["reasons"]
    assert "code changed without test changes" in auth["reasons"]
    assert auth["file_count"] == 1 and auth["lines_added"] == 1
    assert auth["required_approvals"] == 1 and auth["approvals"] == []
    assert auth["auto_approvable"] is False and auth["summary"] is None
    assert billing["required_approvals"] == 2
    assert docs["auto_approvable"] is True and docs["reasons"] == []


def test_overlap_raises_risk(env):
    branch(env["bare"], "agent/auth2", [{"write": "src/auth/login.py", "content": "y = 2\n"},
                                        {"write": "tests/test_login.py", "content": "t\n"}], "Other fix")
    got = {i["branch"]: i for i in items(env["open"])}
    assert any(r.startswith("overlaps with other agent branches") for r in got["agent/auth2"]["reasons"])


# --- detail ---

def test_detail(env):
    r = env["open"].get("/repos/myapp/reviews/agent/auth")
    assert r.status_code == 200
    d = r.json()
    assert d["branch"] == "agent/auth" and d["score"] == 45
    assert d["commits"][0]["subject"] == "Fix login"
    assert d["commits"][0]["session_ids"] == [SID]
    assert d["commits"][0]["tests"] == ["passed"]
    assert d["files"] == [{"path": "src/auth/login.py", "added": 1, "removed": 0, "binary": False}]
    assert "+x = 1" in d["diff"]
    assert d["llm"] is None


def test_detail_transcripts_auth_off(env):
    d = env["open"].get("/repos/myapp/reviews/agent/auth").json()
    text = d["transcripts"][SID]
    lines = text.splitlines()
    assert len(lines) == 200 and lines[0] == "line100" and lines[-1] == "line299"


def test_detail_no_transcript_stored(env):
    d = env["open"].get("/repos/myapp/reviews/agent/docs").json()
    assert d["transcripts"] == {}


def test_detail_unknown(env):
    assert env["open"].get("/repos/myapp/reviews/agent/nope").status_code == 404
    git(env["bare"], "update-ref", "refs/heads/agent/same", git(env["bare"], "rev-parse", "main").strip())
    assert env["open"].get("/repos/myapp/reviews/agent/same").status_code == 404
    assert env["open"].get("/repos/nope/reviews").status_code == 404


# --- approve ---

def approve(client, b, reviewer=None, headers=None):
    body = {"reviewer": reviewer} if reviewer is not None else {}
    return client.post(f"/repos/myapp/reviews/{b}/approve", json=body, headers=headers or {})


def test_approve_needs_reviewer_when_auth_off(env):
    assert approve(env["open"], "agent/docs").status_code == 400
    assert approve(env["open"], "agent/docs", reviewer="").status_code == 400


def test_approve_queues_when_enough(env):
    r = approve(env["open"], "agent/auth", reviewer="alice")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["approvals"] == ["alice"] and d["required_approvals"] == 1
    assert d["queued"] is True and d["queue_entry_id"]
    e = mergequeue.get(env["db"], d["queue_entry_id"])
    assert e.branch == "agent/auth" and e.sha == env["shas"]["agent/auth"] and e.session_id == SID
    assert {i["branch"]: i for i in items(env["open"])}["agent/auth"]["queue_status"] == "queued"


def test_two_approvals_needed(env):
    first = approve(env["open"], "agent/billing", reviewer="alice").json()
    assert first["queued"] is False and first["queue_entry_id"] is None
    again = approve(env["open"], "agent/billing", reviewer="alice").json()
    assert again["approvals"] == ["alice"] and again["queued"] is False
    second = approve(env["open"], "agent/billing", reviewer="bob").json()
    assert second["approvals"] == ["alice", "bob"] and second["queued"] is True
    assert mergequeue.get(env["db"], second["queue_entry_id"]).session_id is None


def test_no_double_queue(env):
    first = approve(env["open"], "agent/auth", reviewer="alice").json()
    second = approve(env["open"], "agent/auth", reviewer="bob").json()
    assert second["queued"] is True and second["queue_entry_id"] == first["queue_entry_id"]
    assert len(mergequeue.list_entries(env["db"], "myapp")) == 1


def test_approval_bound_to_sha(env):
    approve(env["open"], "agent/billing", reviewer="alice")
    branch(env["bare"], "agent/billing", [{"write": "billing/more.py", "content": "m\n"}], "More",
           base=env["shas"]["agent/billing"])
    got = {i["branch"]: i for i in items(env["open"])}["agent/billing"]
    assert got["approvals"] == []


def test_approve_unknown_branch(env):
    assert approve(env["open"], "agent/nope", reviewer="alice").status_code == 404


# --- summarize ---

def test_summarize_and_cache(env):
    r = env["open"].post("/repos/myapp/reviews/agent/auth/summarize", json={})
    assert r.status_code == 200, r.text
    assert r.json() == {"summary": "Adds a login fix.", "mismatches": ["Claims tests; none added."],
                        "model": "claude-opus-5-5"}
    desc, diff = env["reviewer"].calls[0]
    assert "Fix login" in desc and "Also adds tests." in desc
    assert "+x = 1" in diff
    env["open"].post("/repos/myapp/reviews/agent/auth/summarize")
    assert len(env["reviewer"].calls) == 1
    env["open"].post("/repos/myapp/reviews/agent/auth/summarize", json={"refresh": True})
    assert len(env["reviewer"].calls) == 2
    detail = env["open"].get("/repos/myapp/reviews/agent/auth").json()
    assert detail["llm"]["mismatches"] == ["Claims tests; none added."]
    assert {i["branch"]: i for i in items(env["open"])}["agent/auth"]["summary"] == "Adds a login fix."


def test_summarize_without_reviewer(env):
    client = TestClient(create_app(env["root"], env["db"]))
    assert client.post("/repos/myapp/reviews/agent/auth/summarize").status_code == 503


def test_summarize_llm_error(env):
    client = TestClient(create_app(env["root"], env["db"], reviewer=FakeReviewer(error=LLMReviewError("down"))))
    r = client.post("/repos/myapp/reviews/agent/auth/summarize")
    assert r.status_code == 502
    assert "down" in r.json()["detail"]


def test_summarize_unknown_branch(env):
    assert env["open"].post("/repos/myapp/reviews/agent/nope/summarize").status_code == 404


# --- auth ---

def test_auth_required(env):
    assert env["auth"].get("/repos/myapp/reviews").status_code == 401


def test_read_token(env):
    _, h = tok(env, ["read"])
    assert len(items(env["auth"], h)) == 3
    d = env["auth"].get("/repos/myapp/reviews/agent/auth", headers=h).json()
    assert "transcripts" not in d
    assert approve(env["auth"], "agent/auth", headers=h).status_code == 403
    assert env["auth"].post("/repos/myapp/reviews/agent/auth/summarize", headers=h).status_code == 403


def test_review_token_with_label(env):
    _, h = tok(env, ["read", "review"], label="Alice")
    d = env["auth"].get("/repos/myapp/reviews/agent/auth", headers=h).json()
    assert SID in d["transcripts"]
    r = approve(env["auth"], "agent/auth", reviewer="someone-else", headers=h).json()
    assert r["approvals"] == ["Alice"]


def test_review_token_without_label_uses_id(env):
    t, h = tok(env, ["read", "review"])
    assert approve(env["auth"], "agent/auth", headers=h).json()["approvals"] == [t.id]


def test_review_only_token_cannot_list(env):
    _, h = tok(env, ["review"])
    assert env["auth"].get("/repos/myapp/reviews", headers=h).status_code == 403
    assert approve(env["auth"], "agent/auth", headers=h).status_code == 200


def test_wrong_repo_token(env):
    _, h = tok(env, ["read", "review"], repo="other")
    assert env["auth"].get("/repos/myapp/reviews", headers=h).status_code == 403
