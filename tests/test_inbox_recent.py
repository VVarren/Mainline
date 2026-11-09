import os
import subprocess

import pytest
from fastapi.testclient import TestClient

from mainline import mergequeue
from mainline.gitwrite import build_commit
from mainline.server import create_app
from mainline.tokens import create_token

ENV_BASE = dict(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
S = "1" * 40
M = "abcdef1234567890abcdef1234567890abcdef12"


def git(repo, *args):
    env = dict(os.environ)
    env.update(ENV_BASE, GIT_AUTHOR_NAME="S", GIT_AUTHOR_EMAIL="s@e.x",
               GIT_COMMITTER_NAME="S", GIT_COMMITTER_EMAIL="s@e.x")
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True, encoding="utf-8", env=env).stdout


@pytest.fixture
def env(tmp_path):
    w = tmp_path / "work"
    w.mkdir()
    git(w, "init", "-q", "-b", "main")
    (w / "README.md").write_text("hi\n")
    git(w, "add", ".")
    git(w, "commit", "-q", "-m", "seed")
    root = tmp_path / "repos"
    root.mkdir()
    bare = root / "myapp.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(w), str(bare)], check=True,
                   env={**os.environ, **ENV_BASE})
    db = tmp_path / "data" / "server.db"
    return {"root": root, "bare": bare, "db": db, "client": TestClient(create_app(root, db))}


def history(env):
    """Two merged, one rejected (multi-line, HTML in log), one still queued."""
    db = env["db"]
    a = mergequeue.enqueue(db, repo="myapp", branch="agent/a", sha=S)
    b = mergequeue.enqueue(db, repo="myapp", branch="agent/b", sha=S)
    c = mergequeue.enqueue(db, repo="myapp", branch="agent/c", sha=S)
    mergequeue.next_batch(db, "myapp", 3)
    mergequeue.finish(db, a.id, status="merged", merged_sha=M)
    mergequeue.finish(db, b.id, status="merged", merged_sha=M)
    mergequeue.finish(db, c.id, status="rejected", log="\n\n  <b>FAILED</b> test_x  \nmore detail\n")
    d = mergequeue.enqueue(db, repo="myapp", branch="agent/d", sha=S)
    mergequeue.enqueue(db, repo="other", branch="agent/zzz", sha=S)
    return a, b, c, d


# --- JSON ---

def test_json_recent(env):
    a, b, c, d = history(env)
    r = env["client"].get("/repos/myapp/reviews")
    assert r.status_code == 200
    data = r.json()
    assert data["items"] == []
    assert [e["id"] for e in data["recent"]] == [d.id, c.id, b.id, a.id]
    assert set(data["recent"][0]) == {"id", "repo", "branch", "sha", "session_id", "status", "flaky",
                                      "log", "merged_sha", "created_at", "updated_at"}
    assert data["recent"][1]["status"] == "rejected"


def test_json_recent_empty(env):
    assert env["client"].get("/repos/myapp/reviews").json() == {"items": [], "recent": []}


# --- page ---

def test_empty_state_with_history(env):
    history(env)
    html = env["client"].get("/review/myapp").text
    assert "Nothing waiting for review." in html
    assert "2 merged recently." in html
    assert "Nothing to review." not in html


def test_recent_table(env):
    history(env)
    html = env["client"].get("/review/myapp").text
    assert "<h2>Recent queue activity</h2>" in html
    section = html.split("<h2>Recent queue activity</h2>", 1)[1]
    assert section.index("agent/d") < section.index("agent/c") < section.index("agent/b") < section.index("agent/a")
    for status in ("queued", "rejected", "merged"):
        assert status in section
    assert M[:7] in section and M[:8] not in section
    assert "agent/zzz" not in html


def test_rejected_log_line_escaped(env):
    history(env)
    html = env["client"].get("/review/myapp").text
    assert "&lt;b&gt;FAILED&lt;/b&gt; test_x" in html
    assert "<b>FAILED</b>" not in html
    assert "more detail" not in html


def test_no_history(env):
    html = env["client"].get("/review/myapp").text
    assert "Nothing waiting for review." in html
    assert "merged recently" not in html
    assert "<h2>Recent queue activity</h2>" in html
    assert "No queue activity yet." in html


def test_section_shown_with_review_items(env):
    sha = build_commit(env["bare"], git(env["bare"], "rev-parse", "main").strip(),
                       [{"write": "a.py", "content": "a\n"}], "Add a", "A", "a@e.x")
    git(env["bare"], "update-ref", "refs/heads/agent/open", sha)
    history(env)
    html = env["client"].get("/review/myapp").text
    assert 'href="/review/myapp/agent/open"' in html
    assert "Nothing waiting for review." not in html
    assert "<h2>Recent queue activity</h2>" in html
    assert env["client"].get("/repos/myapp/reviews").json()["items"][0]["branch"] == "agent/open"


def test_reverted_shows_log_merged_does_not(env):
    db = env["db"]
    v = mergequeue.enqueue(db, repo="myapp", branch="agent/v", sha=S)
    m = mergequeue.enqueue(db, repo="myapp", branch="agent/m", sha=S)
    mergequeue.next_batch(db, "myapp", 2)
    mergequeue.finish(db, v.id, status="reverted", log="broke main on test_y")
    mergequeue.finish(db, m.id, status="merged", merged_sha=M, log="CI passed")
    html = env["client"].get("/review/myapp").text
    assert "broke main on test_y" in html
    assert "CI passed" not in html


# --- auth ---

def test_auth(env):
    history(env)
    client = TestClient(create_app(env["root"], env["db"], require_auth=True))
    _, s = create_token(env["db"], repo="myapp", branches=["agent/*"], paths=[], actions=["read"])
    r = client.get("/repos/myapp/reviews", headers={"Authorization": f"Bearer {s}"})
    assert r.status_code == 200 and len(r.json()["recent"]) == 4
    client.post("/review/login", data={"token": s, "next": "/review/myapp"})
    assert "2 merged recently." in client.get("/review/myapp").text
    assert client.get("/repos/myapp/reviews").status_code == 401
