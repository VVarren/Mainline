import os
import subprocess
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from agentcommit import cli, leases
from agentcommit.server import create_app
from agentcommit.store import get_session, open_store

A = "session-a"
B = "session-b"
ENV_BASE = dict(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")


def git(repo, *args):
    env = dict(os.environ)
    env.update(ENV_BASE, GIT_AUTHOR_NAME="S", GIT_AUTHOR_EMAIL="s@e.x",
               GIT_COMMITTER_NAME="S", GIT_COMMITTER_EMAIL="s@e.x")
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True, encoding="utf-8", env=env).stdout


def ref(bare, branch):
    r = subprocess.run(["git", "-C", str(bare), "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"],
                       capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else None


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
    db = tmp_path / "data" / "server.db"
    return {"root": root, "db": db, "bare": bare, "main": git(bare, "rev-parse", "main").strip(),
            "client": TestClient(create_app(root, db)),
            "enforcing": TestClient(create_app(root, db, enforce_leases=True))}


def body(base, branch="agent/a", holder=A, ops=None, transcript=None):
    prov = {"model": "m", "session_id": holder}
    if transcript:
        prov["transcript"] = transcript
    return {"branch": branch, "base": base,
            "ops": ops or [{"write": "src/billing/new.py", "content": "n\n"}],
            "message": "Change", "provenance": prov}


def post(client, b, key=None):
    return client.post("/repos/myapp/changes", json=b, headers={"Idempotency-Key": key} if key else {})


def lease(env, path, holder=B, mode="write", **kw):
    return leases.acquire(env["db"], repo="myapp", path=path, mode=mode, holder=holder, **kw)


# --- lease warnings ---

def test_lease_warning(env):
    l = lease(env, "src/billing")
    r = post(env["client"], body(env["main"]))
    assert r.status_code == 201, r.text
    assert r.json()["warnings"] == [
        {"kind": "lease", "path": "src/billing", "holder": B, "lease_id": l.id},
    ]


def test_read_lease_no_warning(env):
    lease(env, "src/billing", mode="read")
    r = post(env["client"], body(env["main"]))
    assert r.status_code == 201
    assert "warnings" not in r.json()


def test_own_lease_no_warning(env):
    lease(env, "src/billing", holder=A)
    assert "warnings" not in post(env["client"], body(env["main"])).json()


def test_expired_lease_no_warning(env):
    past = datetime.now(timezone.utc) - timedelta(hours=1)
    lease(env, "src/billing", ttl_seconds=60, now=past)
    assert "warnings" not in post(env["client"], body(env["main"])).json()


def test_unrelated_lease_no_warning(env):
    lease(env, "docs")
    assert "warnings" not in post(env["client"], body(env["main"])).json()


def test_no_warnings_body_unchanged(env):
    d = post(env["client"], body(env["main"])).json()
    assert set(d) == {"status", "sha", "branch"}


# --- branch warnings ---

def test_branch_warning(env):
    post(env["client"], body(env["main"], branch="agent/one", ops=[{"write": "src/billing/pay.py", "content": "1\n"}]))
    r = post(env["client"], body(env["main"], branch="agent/two", holder=B,
                                 ops=[{"write": "src/billing/pay.py", "content": "2\n"}]))
    assert r.status_code == 201
    assert r.json()["warnings"] == [
        {"kind": "branch", "branch": "agent/one", "paths": ["src/billing/pay.py"]},
    ]


def test_own_branch_not_warned(env):
    first = post(env["client"], body(env["main"], branch="agent/one")).json()
    r = post(env["client"], body(first["sha"], branch="agent/one", ops=[{"write": "src/billing/new.py", "content": "2"}]))
    assert "warnings" not in r.json()


def test_lease_then_branch_order(env):
    post(env["client"], body(env["main"], branch="agent/one", holder=B))
    l = lease(env, "src/billing/new.py")
    r = post(env["client"], body(env["main"], branch="agent/two"))
    kinds = [w["kind"] for w in r.json()["warnings"]]
    assert kinds == ["lease", "branch"]
    assert r.json()["warnings"][0]["lease_id"] == l.id


def test_conflict_has_no_warnings(env):
    lease(env, "README.md")
    post(env["client"], body(env["main"], ops=[{"write": "README.md", "content": "A\n"}]))
    r = post(env["client"], body(env["main"], ops=[{"write": "README.md", "content": "B\n"}]))
    assert r.status_code == 409
    assert "warnings" not in r.json()


# --- enforcement ---

def test_enforcement_blocks(env):
    l = lease(env, "src/billing")
    r = post(env["enforcing"], body(env["main"], transcript="SECRET"))
    assert r.status_code == 423
    d = r.json()
    assert d["status"] == "locked"
    assert [x["id"] for x in d["leases"]] == [l.id]
    assert d["leases"][0]["holder"] == B and d["leases"][0]["path"] == "src/billing"
    assert ref(env["bare"], "agent/a") is None
    conn = open_store(env["db"])
    try:
        assert get_session(conn, A) is None
    finally:
        conn.close()


def test_enforcement_allows_own_lease(env):
    lease(env, "src/billing", holder=A)
    assert post(env["enforcing"], body(env["main"])).status_code == 201


def test_enforcement_allows_other_read_lease(env):
    lease(env, "src", holder=B, mode="read")
    assert post(env["enforcing"], body(env["main"])).status_code == 201


def test_read_lease_still_clashes_with_overlapping_write(env):
    # guards the lease rules from task 20: overlap, not exact path, decides clashes
    lease(env, "src/billing", holder=A)
    with pytest.raises(leases.LeaseConflict):
        lease(env, "src", holder=B, mode="read")


def test_enforcement_allows_unrelated(env):
    lease(env, "docs")
    assert post(env["enforcing"], body(env["main"])).status_code == 201


def test_enforcement_off_by_default(env):
    lease(env, "src/billing")
    assert post(env["client"], body(env["main"])).status_code == 201


def test_423_not_stored_under_idempotency_key(env):
    l = lease(env, "src/billing")
    assert post(env["enforcing"], body(env["main"]), key="k1").status_code == 423
    leases.release(env["db"], l.id, B)
    r = post(env["enforcing"], body(env["main"]), key="k1")
    assert r.status_code == 201, r.text


def test_replay_includes_warnings(env):
    lease(env, "src/billing")
    first = post(env["client"], body(env["main"]), key="k2")
    assert "warnings" in first.json()
    again = post(env["client"], body(env["main"]), key="k2")
    assert again.json() == first.json()


def test_delete_op_counts(env):
    lease(env, "src/billing/pay.py")
    r = post(env["enforcing"], body(env["main"], ops=[{"delete": "src/billing/pay.py"}]))
    assert r.status_code == 423


# --- serve flag ---

def serve_client(monkeypatch, env, *extra):
    import uvicorn
    apps = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: apps.append(app))
    assert cli.main(["serve", "--repos-root", str(env["root"]), "--db", str(env["db"]), "--no-auth", *extra]) == 0
    return TestClient(apps[0])


def test_serve_enforce_flag(monkeypatch, env):
    lease(env, "src/billing")
    assert post(serve_client(monkeypatch, env, "--enforce-leases"), body(env["main"])).status_code == 423


def test_serve_default_not_enforcing(monkeypatch, env):
    lease(env, "src/billing")
    assert post(serve_client(monkeypatch, env), body(env["main"])).status_code == 201
