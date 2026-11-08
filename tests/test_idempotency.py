import os
import subprocess

import pytest
from fastapi.testclient import TestClient

from agentcommit import gitwrite, idempotency
from agentcommit.server import create_app

SID = "11111111-2222-3333-4444-555555555555"
ENV_BASE = dict(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")


def git(repo, *args):
    env = dict(os.environ)
    env.update(ENV_BASE, GIT_AUTHOR_NAME="S", GIT_AUTHOR_EMAIL="s@e.x",
               GIT_COMMITTER_NAME="S", GIT_COMMITTER_EMAIL="s@e.x")
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True, encoding="utf-8", env=env).stdout


def make_bare(tmp_path, root, name):
    w = tmp_path / f"work-{name}"
    w.mkdir()
    git(w, "init", "-q", "-b", "main")
    (w / "README.md").write_text("line1\n")
    git(w, "add", ".")
    git(w, "commit", "-q", "-m", "seed")
    bare = root / f"{name}.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(w), str(bare)], check=True,
                   env={**os.environ, **ENV_BASE})
    return bare


@pytest.fixture
def env(tmp_path):
    root = tmp_path / "repos"
    root.mkdir()
    bare = make_bare(tmp_path, root, "myapp")
    other = make_bare(tmp_path, root, "other")
    db = tmp_path / "data" / "p.db"
    app = create_app(root, db)
    return {"app": app, "client": TestClient(app), "bare": bare, "other": other, "db": db,
            "main": git(bare, "rev-parse", "main").strip(),
            "other_main": git(other, "rev-parse", "main").strip()}


def body(base, **over):
    b = {"branch": "agent/fix", "base": base,
         "ops": [{"write": "new.txt", "content": "n\n"}],
         "message": "Add new", "provenance": {"model": "m", "session_id": SID}}
    b.update(over)
    return b


def post(env, b, key=None, repo="myapp", client=None):
    headers = {"Idempotency-Key": key} if key is not None else {}
    return (client or env["client"]).post(f"/repos/{repo}/changes", json=b, headers=headers)


def count(bare, branch="agent/fix"):
    r = subprocess.run(["git", "-C", str(bare), "rev-list", "--count", f"refs/heads/{branch}"],
                       capture_output=True, text=True)
    return int(r.stdout) if r.returncode == 0 else 0


# --- module functions ---

def test_request_hash_stable_and_order_independent():
    assert idempotency.request_hash({"a": 1, "b": [1, 2]}) == idempotency.request_hash({"b": [1, 2], "a": 1})
    assert idempotency.request_hash({"a": 1}) != idempotency.request_hash({"a": 2})
    assert len(idempotency.request_hash({})) == 64


def test_begin_finish_replay(tmp_path):
    db = tmp_path / "d" / "p.db"
    assert idempotency.begin(db, "r", "k", "h1") == ("new", None, None)
    assert idempotency.begin(db, "r", "k", "h1") == ("in_progress", None, None)
    idempotency.finish(db, "r", "k", 201, {"sha": "abc"})
    assert idempotency.begin(db, "r", "k", "h1") == ("replay", 201, {"sha": "abc"})
    assert idempotency.begin(db, "r", "k", "h2") == ("mismatch", None, None)


def test_abandon_frees_key(tmp_path):
    db = tmp_path / "p.db"
    idempotency.begin(db, "r", "k", "h")
    idempotency.abandon(db, "r", "k")
    assert idempotency.begin(db, "r", "k", "h") == ("new", None, None)


def test_abandon_keeps_finished_row(tmp_path):
    db = tmp_path / "p.db"
    idempotency.begin(db, "r", "k", "h")
    idempotency.finish(db, "r", "k", 201, {"x": 1})
    idempotency.abandon(db, "r", "k")
    assert idempotency.begin(db, "r", "k", "h") == ("replay", 201, {"x": 1})


def test_keys_scoped_by_repo(tmp_path):
    db = tmp_path / "p.db"
    assert idempotency.begin(db, "a", "k", "h")[0] == "new"
    assert idempotency.begin(db, "b", "k", "h")[0] == "new"


# --- HTTP ---

def test_retry_returns_same_result(env):
    r1 = post(env, body(env["main"]), key="key-1")
    assert r1.status_code == 201, r1.text
    n = count(env["bare"])
    r2 = post(env, body(env["main"]), key="key-1")
    assert r2.status_code == 201
    assert r2.json() == r1.json()
    assert count(env["bare"]) == n  # no second commit


def test_retry_does_not_call_apply_change(env, monkeypatch):
    post(env, body(env["main"]), key="key-1")

    def boom(*a, **k):
        raise AssertionError("apply_change called on replay")

    monkeypatch.setattr(gitwrite, "apply_change", boom)
    assert post(env, body(env["main"]), key="key-1").status_code == 201


def test_conflict_is_replayed(env):
    post(env, body(env["main"], ops=[{"write": "README.md", "content": "A\n"}]))
    r1 = post(env, body(env["main"], ops=[{"write": "README.md", "content": "B\n"}]), key="c")
    assert r1.status_code == 409
    r2 = post(env, body(env["main"], ops=[{"write": "README.md", "content": "B\n"}]), key="c")
    assert r2.status_code == 409
    assert r2.json() == r1.json()


def test_same_key_different_body(env):
    post(env, body(env["main"]), key="key-1")
    r = post(env, body(env["main"], message="Different"), key="key-1")
    assert r.status_code == 422
    assert "detail" in r.json()


def test_no_key_commits_twice(env):
    r1 = post(env, body(env["main"]))
    r2 = post(env, body(env["main"]))
    assert r1.status_code == 201 and r2.status_code == 201
    assert r1.json()["sha"] != r2.json()["sha"]


def test_no_key_does_not_create_db(env):
    post(env, body(env["main"]))
    assert not env["db"].exists()


def test_validation_failure_not_stored(env):
    r1 = post(env, body(env["main"], branch="main"), key="fixme")
    assert r1.status_code == 403
    r2 = post(env, body(env["main"]), key="fixme")
    assert r2.status_code == 201, r2.text


def test_bad_op_not_stored(env):
    r1 = post(env, body(env["main"], ops=[{"write": "../x", "content": "1"}]), key="fixme")
    assert r1.status_code == 400
    assert post(env, body(env["main"]), key="fixme").status_code == 201


def test_crash_not_stored(env, monkeypatch):
    real = gitwrite.apply_change

    def crash(*a, **k):
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(gitwrite, "apply_change", crash)
    client = TestClient(env["app"], raise_server_exceptions=False)
    assert post(env, body(env["main"]), key="k", client=client).status_code == 500
    monkeypatch.setattr(gitwrite, "apply_change", real)
    assert post(env, body(env["main"]), key="k").status_code == 201


def test_key_too_long(env):
    assert post(env, body(env["main"]), key="x" * 201).status_code == 400
    assert post(env, body(env["main"]), key="x" * 200).status_code == 201


def test_empty_key(env):
    assert post(env, body(env["main"]), key="").status_code == 400


def test_same_key_two_repos(env):
    r1 = post(env, body(env["main"]), key="shared")
    r2 = post(env, body(env["other_main"]), key="shared", repo="other")
    assert r1.status_code == 201 and r2.status_code == 201
    assert count(env["other"]) == 2


def test_in_progress(env):
    idempotency.begin(env["db"], "myapp", "busy", "whatever")
    r = post(env, body(env["main"]), key="busy")
    assert r.status_code == 409
    assert "detail" in r.json()
    assert count(env["bare"]) == 0


def test_unknown_repo_with_key(env):
    assert post(env, body(env["main"]), key="k", repo="nope").status_code == 404
