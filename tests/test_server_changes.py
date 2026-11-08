import os
import subprocess

import pytest
from fastapi.testclient import TestClient

from agentcommit.server import create_app
from agentcommit.store import get_session, open_store

SID = "11111111-2222-3333-4444-555555555555"
MODEL = "claude-opus-5-5"
ENV_BASE = dict(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")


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
    (w / "README.md").write_text("line1\nline2\n")
    (w / "other.txt").write_text("other\n")
    git(w, "add", ".")
    git(w, "commit", "-q", "-m", "seed")
    root = tmp_path / "repos"
    root.mkdir()
    bare = root / "myapp.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(w), str(bare)], check=True,
                   env={**os.environ, **ENV_BASE})
    db = tmp_path / "data" / "provenance.db"
    client = TestClient(create_app(root, db))
    return {"client": client, "bare": bare, "db": db, "root": root,
            "main": git(bare, "rev-parse", "main").strip()}


def tip(bare, branch):
    return git(bare, "rev-parse", f"refs/heads/{branch}").strip()


def body(base, **over):
    b = {
        "branch": "agent/fix",
        "base": base,
        "ops": [{"write": "new.txt", "content": "n\n"}],
        "message": "Fix token refresh",
        "provenance": {"model": MODEL, "session_id": SID, "prompt": "Fix the refresh bug",
                       "tests": "passed", "transcript": '{"type": "x"}\n'},
    }
    b.update(over)
    return b


def post(env, b, repo="myapp"):
    return env["client"].post(f"/repos/{repo}/changes", json=b)


def stored(db):
    if not db.exists():
        return None
    conn = open_store(db)
    try:
        return get_session(conn, SID)
    finally:
        conn.close()


def trailer(bare, sha, key):
    return git(bare, "log", "-1", f"--format=%(trailers:key={key},valueonly)", sha).strip()


# --- happy path ---

def test_commit_to_new_agent_branch(env):
    r = post(env, body(env["main"]))
    assert r.status_code == 201, r.text
    data = r.json()
    assert data["status"] == "committed"
    assert data["branch"] == "agent/fix"
    assert tip(env["bare"], "agent/fix") == data["sha"]
    assert tip(env["bare"], "main") == env["main"]
    assert git(env["bare"], "show", f"{data['sha']}:new.txt") == "n\n"


def test_trailers_on_commit(env):
    sha = post(env, body(env["main"])).json()["sha"]
    assert trailer(env["bare"], sha, "Session-Id") == SID
    assert trailer(env["bare"], sha, "Agent-Model") == MODEL
    assert trailer(env["bare"], sha, "Tests") == "passed"
    assert git(env["bare"], "log", "-1", "--format=%s", sha).strip() == "Fix token refresh"
    assert "Fix the refresh bug" not in git(env["bare"], "log", "-1", "--format=%B", sha)


def test_transcript_saved(env):
    post(env, body(env["main"]))
    text = stored(env["db"])
    assert text is not None
    assert "Fix the refresh bug" in text
    assert '{"type": "x"}' in text


def test_default_author(env):
    sha = post(env, body(env["main"])).json()["sha"]
    assert git(env["bare"], "log", "-1", "--format=%an <%ae>", sha).strip() == "agentcommit <agentcommit@localhost>"


def test_custom_author(env):
    b = body(env["main"], author={"name": "Fleet Bot", "email": "bot@e.x"})
    sha = post(env, b).json()["sha"]
    assert git(env["bare"], "log", "-1", "--format=%an <%ae>", sha).strip() == "Fleet Bot <bot@e.x>"


def test_minimal_provenance(env):
    b = body(env["main"], provenance={"model": MODEL, "session_id": SID})
    r = post(env, b)
    assert r.status_code == 201, r.text
    assert stored(env["db"]) is None


def test_second_commit_on_same_branch(env):
    first = post(env, body(env["main"])).json()["sha"]
    r = post(env, body(first, ops=[{"write": "b.txt", "content": "b"}]))
    assert r.status_code == 201
    assert r.json()["status"] == "committed"


# --- stale base ---

def test_stale_base_merges(env):
    first = post(env, body(env["main"])).json()["sha"]
    r = post(env, body(env["main"], ops=[{"write": "other.txt", "content": "changed\n"}]))
    assert r.status_code == 201, r.text
    data = r.json()
    assert data["status"] == "merged"
    assert git(env["bare"], "log", "-1", "--format=%P", data["sha"]).split()[0] == first
    assert git(env["bare"], "show", f"{data['sha']}:new.txt") == "n\n"
    assert git(env["bare"], "show", f"{data['sha']}:other.txt") == "changed\n"


def test_conflict(env, tmp_path):
    first = post(env, body(env["main"], ops=[{"write": "README.md", "content": "A\n"}])).json()["sha"]
    db = env["db"]
    db.unlink()
    r = post(env, body(env["main"], ops=[{"write": "README.md", "content": "B\n"}]))
    assert r.status_code == 409
    assert r.json() == {"status": "conflict", "conflicts": ["README.md"]}
    assert tip(env["bare"], "agent/fix") == first
    assert not db.exists()  # transcript not saved for a failed commit


def test_retry_exhausted(env, monkeypatch):
    from agentcommit import gitwrite
    monkeypatch.setattr(gitwrite, "update_branch", lambda *a: False)
    r = post(env, body(env["main"]))
    assert r.status_code == 409
    assert r.json() == {"status": "retry_exhausted", "conflicts": []}
    assert not env["db"].exists()


# --- rejected requests ---

@pytest.mark.parametrize("branch", ["main", "agent/", "agents/x", "feature/agent/x", "AGENT/x"])
def test_forbidden_branch(env, branch):
    r = post(env, body(env["main"], branch=branch))
    assert r.status_code == 403
    assert tip(env["bare"], "main") == env["main"]


def test_invalid_agent_branch_name(env):
    r = post(env, body(env["main"], branch="agent/bad..name"))
    assert r.status_code == 400


@pytest.mark.parametrize("repo", ["nope", "..", ".hidden", "my app"])
def test_unknown_repo(env, repo):
    r = post(env, body(env["main"]), repo=repo)
    assert r.status_code == 404


def test_repo_with_slash(env):
    r = env["client"].post("/repos/a/b/changes", json=body(env["main"]))
    assert r.status_code == 404


def test_bad_op_path(env):
    r = post(env, body(env["main"], ops=[{"write": "../evil", "content": "x"}]))
    assert r.status_code == 400
    assert "detail" in r.json()


def test_delete_missing_file(env):
    r = post(env, body(env["main"], ops=[{"delete": "missing.txt"}]))
    assert r.status_code == 400


def test_unknown_base(env):
    r = post(env, body("0" * 40))
    assert r.status_code == 400


def test_bad_provenance(env):
    b = body(env["main"], provenance={"model": MODEL, "session_id": "has space"})
    r = post(env, b)
    assert r.status_code == 400
    assert not env["db"].exists()


def test_bad_tests_value(env):
    b = body(env["main"], provenance={"model": MODEL, "session_id": SID, "tests": "maybe"})
    assert post(env, b).status_code == 400


def test_spoofed_trailer(env):
    r = post(env, body(env["main"], message="Fix\n\nSession-Id: forged"))
    assert r.status_code == 400


@pytest.mark.parametrize("author", [
    {"name": "", "email": "a@e.x"},
    {"name": "A", "email": ""},
    {"name": "Evil <x@y>", "email": "a@e.x"},
    {"name": "A\nB", "email": "a@e.x"},
])
def test_bad_author(env, author):
    assert post(env, body(env["main"], author=author)).status_code == 400


def test_missing_provenance(env):
    b = body(env["main"])
    del b["provenance"]
    assert post(env, b).status_code == 422


def test_missing_fields(env):
    assert post(env, {"branch": "agent/x"}).status_code == 422


def test_rejected_requests_leave_no_refs(env):
    before = git(env["bare"], "for-each-ref")
    post(env, body(env["main"], branch="main"))
    post(env, body(env["main"], ops=[{"write": "../x", "content": "x"}]))
    post(env, body(env["main"], provenance={"model": MODEL, "session_id": "bad id"}))
    assert git(env["bare"], "for-each-ref") == before


@pytest.mark.parametrize("message", ["", "   ", "\n\n"])
def test_empty_message(env, message):
    before = git(env["bare"], "for-each-ref")
    r = post(env, body(env["main"], message=message))
    assert r.status_code == 400
    assert git(env["bare"], "for-each-ref") == before
    assert not env["db"].exists()
