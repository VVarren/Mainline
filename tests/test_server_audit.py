import os
import subprocess

import pytest
from fastapi.testclient import TestClient

from agentcommit import audit, gitwrite
from agentcommit.audit import recent
from agentcommit.server import create_app
from agentcommit.tokens import create_token

SID = "11111111-2222-3333-4444-555555555555"
BOUND = "bbbbbbbb-2222-3333-4444-555555555555"
ENV_BASE = dict(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
TRANSCRIPT = "SECRET-TRANSCRIPT-sk-live-123"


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
    (w / "README.md").write_text("hello\n")
    git(w, "add", ".")
    git(w, "commit", "-q", "-m", "seed")
    root = tmp_path / "repos"
    root.mkdir()
    bare = root / "myapp.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(w), str(bare)], check=True,
                   env={**os.environ, **ENV_BASE})
    db = tmp_path / "data" / "server.db"
    app = create_app(root, db, require_auth=True, audit=True)
    return {"app": app, "client": TestClient(app), "db": db, "root": root,
            "main": git(bare, "rev-parse", "main").strip()}


def token(env, **kw):
    args = dict(repo="myapp", branches=["agent/*"], paths=[], actions=["read", "commit"])
    args.update(kw)
    return create_token(env["db"], **args)


def auth(s):
    return {"Authorization": f"Bearer {s}"}


def body(base, **over):
    b = {"branch": "agent/fix", "base": base, "ops": [{"write": "a.txt", "content": "a"}],
         "message": "Change", "provenance": {"model": "m", "session_id": SID, "transcript": TRANSCRIPT}}
    b.update(over)
    return b


def only_entry(env):
    rows = recent(env["db"])
    assert len(rows) == 1, rows
    return rows[0]


def test_commit_logged(env):
    tok, s = token(env)
    r = env["client"].post("/repos/myapp/changes", json=body(env["main"]), headers=auth(s))
    assert r.status_code == 201
    e = only_entry(env)
    assert e["method"] == "POST"
    assert e["path"] == "/repos/myapp/changes"
    assert e["status"] == 201
    assert e["repo"] == "myapp"
    assert e["token_id"] == tok.id
    assert e["session_id"] == SID


def test_bound_token_session_used(env):
    tok, s = token(env, session_id=BOUND)
    env["client"].get("/repos/myapp/tree", headers=auth(s))
    e = only_entry(env)
    assert e["session_id"] == BOUND
    assert e["token_id"] == tok.id


def test_read_logged_without_query(env):
    tok, s = token(env)
    r = env["client"].get("/repos/myapp/file", params={"path": "README.md", "rev": "main"}, headers=auth(s))
    assert r.status_code == 200
    e = only_entry(env)
    assert e["path"] == "/repos/myapp/file"
    assert e["method"] == "GET"
    assert e["status"] == 200
    assert e["token_id"] == tok.id
    assert e["session_id"] is None


def test_401_logged(env):
    r = env["client"].get("/repos/myapp/tree", headers={"Authorization": "Bearer ac_0123456789abcdef_nope"})
    assert r.status_code == 401
    e = only_entry(env)
    assert e["status"] == 401
    assert e["token_id"] is None
    assert e["repo"] == "myapp"


def test_403_logged(env):
    tok, s = token(env, actions=["read"])
    r = env["client"].post("/repos/myapp/changes", json=body(env["main"]), headers=auth(s))
    assert r.status_code == 403
    e = only_entry(env)
    assert e["status"] == 403
    assert e["token_id"] == tok.id


def test_404_logged(env):
    _, s = token(env, repo="*")
    assert env["client"].get("/repos/nope/tree", headers=auth(s)).status_code == 404
    e = only_entry(env)
    assert e["status"] == 404
    assert e["repo"] == "nope"


def test_unknown_route_logged(env):
    assert env["client"].get("/nothing/here").status_code == 404
    e = only_entry(env)
    assert e["status"] == 404
    assert e["repo"] is None


def test_422_logged(env):
    _, s = token(env)
    r = env["client"].post("/repos/myapp/changes", json={"junk": True}, headers=auth(s))
    assert r.status_code == 422
    assert only_entry(env)["status"] == 422


def test_500_logged(env, monkeypatch):
    _, s = token(env)

    def boom(*a, **k):
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(gitwrite, "apply_change", boom)
    client = TestClient(env["app"], raise_server_exceptions=False)
    r = client.post("/repos/myapp/changes", json=body(env["main"]), headers=auth(s))
    assert r.status_code == 500
    e = only_entry(env)
    assert e["status"] == 500
    assert e["detail"] == "RuntimeError"


def test_one_entry_per_request(env):
    _, s = token(env)
    for _ in range(3):
        env["client"].get("/repos/myapp/tree", headers=auth(s))
    assert len(recent(env["db"])) == 3


def test_no_secrets_in_audit(env):
    _, s = token(env)
    env["client"].post("/repos/myapp/changes", json=body(env["main"]), headers=auth(s))
    env["client"].get("/repos/myapp/file", params={"path": "README.md"}, headers=auth(s))
    env["client"].get("/repos/myapp/tree", headers={"Authorization": f"Bearer {s}x"})
    text = repr(recent(env["db"]))
    assert s not in text
    assert s.split("_", 2)[2] not in text
    assert TRANSCRIPT not in text
    assert "README.md" not in text  # query string dropped


def test_audit_failure_does_not_change_response(env, monkeypatch):
    _, s = token(env)

    def broken(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(audit, "record", broken)
    r = env["client"].post("/repos/myapp/changes", json=body(env["main"]), headers=auth(s))
    assert r.status_code == 201


def test_audit_with_auth_off(env):
    client = TestClient(create_app(env["root"], env["db"], audit=True))
    r = client.post("/repos/myapp/changes", json=body(env["main"]))
    assert r.status_code == 201
    e = only_entry(env)
    assert e["token_id"] is None
    assert e["session_id"] == SID


def test_audit_off_records_nothing(env):
    client = TestClient(create_app(env["root"], env["db"]))
    client.get("/repos/myapp/tree")
    assert recent(env["db"]) == []
