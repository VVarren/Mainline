import os
import subprocess

import pytest
from fastapi.testclient import TestClient

from agentcommit import leases
from agentcommit.gitwrite import build_commit
from agentcommit.server import create_app
from agentcommit.tokens import create_token

A = "session-a"
B = "session-b"
C = "session-c"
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
    (w / "README.md").write_text("hi\n")
    (w / "src" / "billing").mkdir(parents=True)
    (w / "src" / "billing" / "pay.py").write_text("pay\n")
    git(w, "add", ".")
    git(w, "commit", "-q", "-m", "seed")
    root = tmp_path / "repos"
    root.mkdir()
    bare = root / "myapp.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(w), str(bare)], check=True,
                   env={**os.environ, **ENV_BASE})
    main = git(bare, "rev-parse", "main").strip()
    sha = build_commit(bare, main, [{"write": "src/billing/pay.py", "content": "2\n"}], "m", "A", "a@e.x")
    git(bare, "update-ref", "refs/heads/agent/billing", sha)
    db = tmp_path / "data" / "server.db"
    return {"root": root, "db": db, "bare": bare,
            "open": TestClient(create_app(root, db)),
            "auth": TestClient(create_app(root, db, require_auth=True))}


def lease(env, path, holder=B, mode="write"):
    return leases.acquire(env["db"], repo="myapp", path=path, mode=mode, holder=holder)


def check(client, repo="myapp", headers=None, **body):
    return client.post(f"/repos/{repo}/check", json=body, headers=headers or {})


def h(s):
    return {"Authorization": f"Bearer {s}"}


def token(env, **kw):
    args = dict(repo="myapp", branches=["agent/*"], paths=[], actions=["read", "commit"])
    args.update(kw)
    return create_token(env["db"], **args)[1]


def test_finds_leases_and_branches(env):
    w = lease(env, "src/billing", mode="write")
    r = check(env["open"], paths=["src/billing/pay.py"])
    assert r.status_code == 200, r.text
    d = r.json()
    assert [l["id"] for l in d["leases"]] == [w.id]
    assert d["leases"][0]["holder"] == B
    assert d["branches"] == [{"branch": "agent/billing", "paths": ["src/billing/pay.py"]}]


def test_read_leases_included(env):
    r_ = lease(env, "src", mode="read")
    d = check(env["open"], paths=["src/billing"]).json()
    assert [l["id"] for l in d["leases"]] == [r_.id]
    assert d["leases"][0]["mode"] == "read"


def test_empty_result(env):
    d = check(env["open"], paths=["docs/new.md"])
    assert d.status_code == 200
    assert d.json() == {"leases": [], "branches": []}


def test_own_leases_excluded(env):
    lease(env, "src/billing", holder=A, mode="read")
    other = lease(env, "src/billing/pay.py", holder=C, mode="read")
    d = check(env["open"], paths=["src/billing"], holder=A).json()
    assert [l["id"] for l in d["leases"]] == [other.id]


def test_no_holder_shows_all(env):
    a = lease(env, "src/billing", holder=A, mode="read")
    b = lease(env, "src/billing/x.py", holder=B, mode="read")
    d = check(env["open"], paths=["src/billing"]).json()
    assert [l["id"] for l in d["leases"]] == [a.id, b.id]


def test_lease_listed_once_for_several_paths(env):
    w = lease(env, "src")
    d = check(env["open"], paths=["src/a.py", "src/b.py"]).json()
    assert [l["id"] for l in d["leases"]] == [w.id]


def test_exclude_own_branch(env):
    d = check(env["open"], paths=["src/billing"], branch="agent/billing").json()
    assert d["branches"] == []


def test_check_changes_nothing(env):
    before = git(env["bare"], "for-each-ref")
    check(env["open"], paths=["src/billing"], holder=A)
    assert git(env["bare"], "for-each-ref") == before
    assert leases.active(env["db"], "myapp") == []


@pytest.mark.parametrize("paths", [[], ["../x"], ["/abs"], [".git/config"]])
def test_bad_paths(env, paths):
    assert check(env["open"], paths=paths).status_code == 400


def test_missing_paths_422(env):
    assert env["open"].post("/repos/myapp/check", json={"holder": A}).status_code == 422


def test_unknown_repo(env):
    r = check(env["open"], repo="nope", paths=["a"])
    assert r.status_code == 404
    assert r.json()["detail"] != "Not Found"  # the route exists; the repo doesn't


# --- auth ---

def test_auth_required(env):
    assert check(env["auth"], paths=["a"]).status_code == 401


def test_read_action_required(env):
    assert check(env["auth"], headers=h(token(env, actions=["commit"])), paths=["a"]).status_code == 403
    assert check(env["auth"], headers=h(token(env, actions=["read"])), paths=["a"]).status_code == 200


def test_path_scope(env):
    s = token(env, paths=["src/billing"])
    assert check(env["auth"], headers=h(s), paths=["src/billing/pay.py"]).status_code == 200
    assert check(env["auth"], headers=h(s), paths=["src/billing/pay.py", "README.md"]).status_code == 403
    assert check(env["auth"], headers=h(s), paths=[""]).status_code == 403


def test_wrong_repo_token(env):
    assert check(env["auth"], headers=h(token(env, repo="other")), paths=["a"]).status_code == 403


def test_bound_token_excludes_own(env):
    lease(env, "src/billing", holder=A)
    s = token(env, session_id=A)
    d = check(env["auth"], headers=h(s), paths=["src/billing"]).json()
    assert d["leases"] == []
    assert check(env["auth"], headers=h(s), paths=["src/billing"], holder=B).status_code == 403


def test_no_main_branch_still_works(env):
    git(env["bare"], "update-ref", "-d", "refs/heads/main")
    w = lease(env, "src")
    d = check(env["open"], paths=["src"]).json()
    assert [l["id"] for l in d["leases"]] == [w.id]
    assert d["branches"] == []
