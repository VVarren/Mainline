import os
import subprocess
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from agentcommit import mergequeue
from agentcommit.gitwrite import build_commit
from agentcommit.server import create_app
from agentcommit.tokens import create_token

A = "session-a"
B = "session-b"
ENV_BASE = dict(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
KEYS = {"id", "repo", "branch", "sha", "session_id", "status", "flaky", "log", "merged_sha",
        "created_at", "updated_at"}


def git(repo, *args):
    env = dict(os.environ)
    env.update(ENV_BASE, GIT_AUTHOR_NAME="S", GIT_AUTHOR_EMAIL="s@e.x",
               GIT_COMMITTER_NAME="S", GIT_COMMITTER_EMAIL="s@e.x")
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True, encoding="utf-8", env=env).stdout


def make_repo(tmp_path, root, name):
    w = tmp_path / f"work-{name}"
    w.mkdir()
    git(w, "init", "-q", "-b", "main")
    (w / "README.md").write_text("hi\n")
    git(w, "add", ".")
    git(w, "commit", "-q", "-m", "seed")
    bare = root / f"{name}.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(w), str(bare)], check=True,
                   env={**os.environ, **ENV_BASE})
    main = git(bare, "rev-parse", "main").strip()
    for branch in ("agent/a", "agent/b", "agent/billing/x"):
        sha = build_commit(bare, main, [{"write": f"{branch.replace('/', '_')}.txt", "content": "x"}], "c", "A", "a@e.x")
        git(bare, "update-ref", f"refs/heads/{branch}", sha)
    return bare


@pytest.fixture
def env(tmp_path):
    root = tmp_path / "repos"
    root.mkdir()
    bare = make_repo(tmp_path, root, "myapp")
    make_repo(tmp_path, root, "other")
    db = tmp_path / "data" / "server.db"
    return {"root": root, "db": db, "bare": bare,
            "open": TestClient(create_app(root, db)),
            "auth": TestClient(create_app(root, db, require_auth=True))}


def tok(env, **kw):
    args = dict(repo="myapp", branches=["agent/*"], paths=[], actions=["read", "commit"])
    args.update(kw)
    return {"Authorization": f"Bearer {create_token(env['db'], **args)[1]}"}


def enqueue(client, branch="agent/a", repo="myapp", headers=None, **extra):
    return client.post(f"/repos/{repo}/queue", json={"branch": branch, **extra}, headers=headers or {})


# --- enqueue ---

def test_enqueue(env):
    r = enqueue(env["open"], session_id=A)
    assert r.status_code == 201, r.text
    d = r.json()
    assert set(d) == KEYS
    assert d["branch"] == "agent/a" and d["repo"] == "myapp" and d["status"] == "queued"
    assert d["sha"] == git(env["bare"], "rev-parse", "refs/heads/agent/a").strip()
    assert d["session_id"] == A and d["flaky"] is False and d["log"] is None
    datetime.fromisoformat(d["created_at"])


def test_enqueue_without_session(env):
    assert enqueue(env["open"]).json()["session_id"] is None


def test_duplicate_409(env):
    enqueue(env["open"])
    assert enqueue(env["open"]).status_code == 409


@pytest.mark.parametrize("branch", ["main", "agent/", "feature/x"])
def test_non_agent_branch_403(env, branch):
    assert enqueue(env["open"], branch=branch).status_code == 403


def test_invalid_branch_400(env):
    assert enqueue(env["open"], branch="agent/bad..name").status_code == 400


def test_missing_branch_404(env):
    r = enqueue(env["open"], branch="agent/nope")
    assert r.status_code == 404
    assert r.json()["detail"] != "Not Found"  # the route exists; the branch doesn't


def test_unknown_repo_404(env):
    r = enqueue(env["open"], repo="nope")
    assert r.status_code == 404
    assert r.json()["detail"] != "Not Found"


def test_bad_session_400(env):
    assert enqueue(env["open"], session_id="has space").status_code == 400


# --- list / get ---

def test_list_and_filter(env):
    a = enqueue(env["open"], branch="agent/a").json()
    b = enqueue(env["open"], branch="agent/b").json()
    r = env["open"].get("/repos/myapp/queue")
    assert r.status_code == 200
    assert [e["id"] for e in r.json()["entries"]] == [a["id"], b["id"]]
    mergequeue.next_batch(env["db"], "myapp", 1)
    q = env["open"].get("/repos/myapp/queue", params={"status": "queued"}).json()["entries"]
    assert [e["id"] for e in q] == [b["id"]]
    assert env["open"].get("/repos/myapp/queue", params={"status": "bogus"}).status_code == 400
    assert env["open"].get("/repos/other/queue").json() == {"entries": []}


def test_get_entry(env):
    a = enqueue(env["open"]).json()
    mergequeue.finish(env["db"], a["id"], status="rejected", log="CI said no")
    r = env["open"].get(f"/repos/myapp/queue/{a['id']}")
    assert r.status_code == 200
    assert r.json()["status"] == "rejected" and r.json()["log"] == "CI said no"


def test_get_unknown_or_other_repo(env):
    a = enqueue(env["open"]).json()
    assert env["open"].get("/repos/myapp/queue/0123456789abcdef").status_code == 404
    assert env["open"].get(f"/repos/other/queue/{a['id']}").status_code == 404


# --- delete ---

def test_delete(env):
    a = enqueue(env["open"]).json()
    r = env["open"].delete(f"/repos/myapp/queue/{a['id']}")
    assert r.status_code == 204 and r.content == b""
    assert mergequeue.get(env["db"], a["id"]).status == "removed"
    assert enqueue(env["open"]).status_code == 201   # can queue again after removal


def test_delete_not_queued_409(env):
    a = enqueue(env["open"]).json()
    mergequeue.next_batch(env["db"], "myapp", 1)
    assert env["open"].delete(f"/repos/myapp/queue/{a['id']}").status_code == 409


def test_delete_unknown_or_other_repo(env):
    a = enqueue(env["open"]).json()
    assert env["open"].delete("/repos/myapp/queue/0123456789abcdef").status_code == 404
    assert env["open"].delete(f"/repos/other/queue/{a['id']}").status_code == 404


# --- auth ---

def test_auth_required(env):
    assert enqueue(env["auth"]).status_code == 401
    assert env["auth"].get("/repos/myapp/queue").status_code == 401


def test_read_token(env):
    h = tok(env, actions=["read"])
    assert enqueue(env["auth"], headers=h).status_code == 403
    assert env["auth"].get("/repos/myapp/queue", headers=h).status_code == 200


def test_commit_token(env):
    h = tok(env, actions=["commit"])
    a = enqueue(env["auth"], headers=h)
    assert a.status_code == 201
    assert env["auth"].get("/repos/myapp/queue", headers=h).status_code == 403
    assert env["auth"].get(f"/repos/myapp/queue/{a.json()['id']}", headers=h).status_code == 403
    assert env["auth"].delete(f"/repos/myapp/queue/{a.json()['id']}", headers=h).status_code == 204


def test_branch_scope(env):
    h = tok(env, branches=["agent/billing/*"])
    assert enqueue(env["auth"], branch="agent/a", headers=h).status_code == 403
    assert enqueue(env["auth"], branch="agent/billing/x", headers=h).status_code == 201
    other = enqueue(env["open"], branch="agent/b").json()
    assert env["auth"].delete(f"/repos/myapp/queue/{other['id']}", headers=h).status_code == 403


def test_path_limited_token_can_queue(env):
    h = tok(env, paths=["src/billing"])
    assert enqueue(env["auth"], headers=h).status_code == 201


def test_bound_session(env):
    h = tok(env, session_id=A)
    r = enqueue(env["auth"], headers=h)
    assert r.json()["session_id"] == A
    assert enqueue(env["auth"], branch="agent/b", headers=h, session_id=B).status_code == 403


def test_wrong_repo_token(env):
    h = tok(env, repo="other")
    assert enqueue(env["auth"], headers=h).status_code == 403
    assert env["auth"].get("/repos/myapp/queue", headers=h).status_code == 403
