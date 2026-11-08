import os
import subprocess
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from agentcommit import leases
from agentcommit.server import create_app
from agentcommit.tokens import create_token

A = "session-a"
B = "session-b"
ENV_BASE = dict(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")


def make_repo(tmp_path, root, name):
    w = tmp_path / f"work-{name}"
    w.mkdir()
    env = {**os.environ, **ENV_BASE, "GIT_AUTHOR_NAME": "S", "GIT_AUTHOR_EMAIL": "s@e.x",
           "GIT_COMMITTER_NAME": "S", "GIT_COMMITTER_EMAIL": "s@e.x"}
    subprocess.run(["git", "-C", str(w), "init", "-q", "-b", "main"], check=True, env=env)
    (w / "README.md").write_text("hi\n")
    subprocess.run(["git", "-C", str(w), "add", "."], check=True, env=env)
    subprocess.run(["git", "-C", str(w), "commit", "-q", "-m", "seed"], check=True, env=env)
    subprocess.run(["git", "clone", "-q", "--bare", str(w), str(root / f"{name}.git")], check=True, env=env)


@pytest.fixture
def env(tmp_path):
    root = tmp_path / "repos"
    root.mkdir()
    make_repo(tmp_path, root, "myapp")
    make_repo(tmp_path, root, "other")
    db = tmp_path / "data" / "server.db"
    return {"root": root, "db": db,
            "open": TestClient(create_app(root, db)),
            "auth": TestClient(create_app(root, db, require_auth=True))}


def token(env, **kw):
    args = dict(repo="myapp", branches=["agent/*"], paths=[], actions=["read", "commit"])
    args.update(kw)
    return create_token(env["db"], **args)[1]


def h(s):
    return {"Authorization": f"Bearer {s}"}


def take(client, repo="myapp", headers=None, **body):
    b = {"path": "src/a.py", "mode": "write", "holder": A}
    b.update(body)
    return client.post(f"/repos/{repo}/leases", json=b, headers=headers or {})


# --- acquire (auth off) ---

def test_acquire(env):
    r = take(env["open"], ttl_seconds=120)
    assert r.status_code == 201, r.text
    d = r.json()
    assert set(d) == {"id", "repo", "path", "mode", "holder", "created_at", "expires_at", "released_at"}
    assert d["repo"] == "myapp" and d["path"] == "src/a.py" and d["mode"] == "write" and d["holder"] == A
    assert d["released_at"] is None
    created = datetime.fromisoformat(d["created_at"])
    expires = datetime.fromisoformat(d["expires_at"])
    assert (expires - created).total_seconds() == 120


def test_acquire_default_ttl(env):
    d = take(env["open"]).json()
    span = datetime.fromisoformat(d["expires_at"]) - datetime.fromisoformat(d["created_at"])
    assert span.total_seconds() == 600


def test_conflict(env):
    first = take(env["open"]).json()
    r = take(env["open"], holder=B, path="src")
    assert r.status_code == 409
    assert r.json()["status"] == "conflict"
    assert [c["id"] for c in r.json()["conflicts"]] == [first["id"]]


def test_read_leases_share(env):
    assert take(env["open"], mode="read").status_code == 201
    assert take(env["open"], mode="read", holder=B).status_code == 201


@pytest.mark.parametrize("body", [
    {"mode": "exclusive"}, {"path": "../x"}, {"ttl_seconds": 0}, {"ttl_seconds": 99999},
    {"holder": "has space"}, {"holder": None}, {"holder": ""},
])
def test_bad_input(env, body):
    assert take(env["open"], **body).status_code == 400


def test_unknown_repo(env):
    assert take(env["open"], repo="nope").status_code == 404


# --- list ---

def test_list(env):
    a = take(env["open"], path="src/billing").json()
    b = take(env["open"], path="docs/x.md", holder=B).json()
    r = env["open"].get("/repos/myapp/leases")
    assert r.status_code == 200
    assert [l["id"] for l in r.json()["leases"]] == [a["id"], b["id"]]
    r = env["open"].get("/repos/myapp/leases", params={"path": "src/billing/pay.py"})
    assert [l["id"] for l in r.json()["leases"]] == [a["id"]]
    assert env["open"].get("/repos/other/leases").json() == {"leases": []}


def test_list_bad_path(env):
    assert env["open"].get("/repos/myapp/leases", params={"path": "../x"}).status_code == 400


# --- renew ---

def test_renew(env):
    d = take(env["open"], ttl_seconds=60).json()
    r = env["open"].post(f"/repos/myapp/leases/{d['id']}/renew", json={"holder": A, "ttl_seconds": 900})
    assert r.status_code == 200, r.text
    assert r.json()["id"] == d["id"]
    assert datetime.fromisoformat(r.json()["expires_at"]) > datetime.fromisoformat(d["expires_at"])


def test_renew_other_holder_404(env):
    d = take(env["open"]).json()
    assert env["open"].post(f"/repos/myapp/leases/{d['id']}/renew", json={"holder": B}).status_code == 404


def test_renew_unknown_404(env):
    assert env["open"].post("/repos/myapp/leases/0123456789abcdef/renew", json={"holder": A}).status_code == 404


def test_renew_wrong_repo_404(env):
    d = take(env["open"]).json()
    assert env["open"].post(f"/repos/other/leases/{d['id']}/renew", json={"holder": A}).status_code == 404


def test_renew_needs_holder(env):
    d = take(env["open"]).json()
    assert env["open"].post(f"/repos/myapp/leases/{d['id']}/renew", json={}).status_code == 400


def test_renew_bad_ttl(env):
    d = take(env["open"]).json()
    r = env["open"].post(f"/repos/myapp/leases/{d['id']}/renew", json={"holder": A, "ttl_seconds": 0})
    assert r.status_code == 400


# --- release ---

def test_release(env):
    d = take(env["open"]).json()
    r = env["open"].delete(f"/repos/myapp/leases/{d['id']}", params={"holder": A})
    assert r.status_code == 204
    assert r.content == b""
    assert env["open"].get("/repos/myapp/leases").json() == {"leases": []}
    assert env["open"].delete(f"/repos/myapp/leases/{d['id']}", params={"holder": A}).status_code == 404


def test_release_other_holder_404(env):
    d = take(env["open"]).json()
    assert env["open"].delete(f"/repos/myapp/leases/{d['id']}", params={"holder": B}).status_code == 404
    assert len(env["open"].get("/repos/myapp/leases").json()["leases"]) == 1


def test_release_wrong_repo_404(env):
    d = take(env["open"]).json()
    assert env["open"].delete(f"/repos/other/leases/{d['id']}", params={"holder": A}).status_code == 404


def test_release_needs_holder(env):
    d = take(env["open"]).json()
    assert env["open"].delete(f"/repos/myapp/leases/{d['id']}").status_code == 400


# --- leases.get ---

def test_get(env):
    d = take(env["open"]).json()
    lease = leases.get(env["db"], d["id"])
    assert lease.id == d["id"] and lease.holder == A
    assert leases.get(env["db"], "0123456789abcdef") is None


def test_get_missing_db(tmp_path):
    db = tmp_path / "nope.db"
    assert leases.get(db, "0123456789abcdef") is None
    assert not db.exists()


# --- auth ---

def test_auth_required(env):
    assert take(env["auth"]).status_code == 401
    assert env["auth"].get("/repos/myapp/leases").status_code == 401


def test_bound_token_holder(env):
    s = token(env, session_id=A)
    r = take(env["auth"], headers=h(s), holder=None)
    assert r.status_code == 201
    assert r.json()["holder"] == A
    assert take(env["auth"], headers=h(s), holder=A, path="b.py").status_code == 201
    assert take(env["auth"], headers=h(s), holder=B, path="c.py").status_code == 403


def test_bound_token_release_and_renew(env):
    s = token(env, session_id=A)
    d = take(env["auth"], headers=h(s), holder=None).json()
    r = env["auth"].post(f"/repos/myapp/leases/{d['id']}/renew", json={}, headers=h(s))
    assert r.status_code == 200
    assert env["auth"].delete(f"/repos/myapp/leases/{d['id']}", params={"holder": B}, headers=h(s)).status_code == 403
    assert env["auth"].delete(f"/repos/myapp/leases/{d['id']}", headers=h(s)).status_code == 204


def test_unbound_token_needs_holder(env):
    s = token(env)
    assert take(env["auth"], headers=h(s), holder=None).status_code == 400
    assert take(env["auth"], headers=h(s), holder=B).status_code == 201


def test_read_token_cannot_take_write_lease(env):
    s = token(env, actions=["read"])
    assert take(env["auth"], headers=h(s), mode="write").status_code == 403
    assert take(env["auth"], headers=h(s), mode="read").status_code == 201


def test_commit_token_cannot_take_read_lease_or_list(env):
    s = token(env, actions=["commit"])
    assert take(env["auth"], headers=h(s), mode="read").status_code == 403
    assert env["auth"].get("/repos/myapp/leases", headers=h(s)).status_code == 403
    assert take(env["auth"], headers=h(s), mode="write").status_code == 201


def test_path_limited_token(env):
    s = token(env, paths=["src/billing"])
    assert take(env["auth"], headers=h(s), path="src/billing/a.py").status_code == 201
    assert take(env["auth"], headers=h(s), path="docs/x.md").status_code == 403
    assert take(env["auth"], headers=h(s), path="").status_code == 403
    assert env["auth"].get("/repos/myapp/leases", headers=h(s)).status_code == 403
    r = env["auth"].get("/repos/myapp/leases", params={"path": "src/billing"}, headers=h(s))
    assert r.status_code == 200
    assert env["auth"].get("/repos/myapp/leases", params={"path": "docs"}, headers=h(s)).status_code == 403


def test_wrong_repo_token(env):
    s = token(env, repo="other")
    assert take(env["auth"], headers=h(s)).status_code == 403
    assert take(env["auth"], repo="nope", headers=h(s)).status_code == 403


def test_star_repo_token_unknown_repo_404(env):
    s = token(env, repo="*")
    assert take(env["auth"], repo="nope", headers=h(s)).status_code == 404
