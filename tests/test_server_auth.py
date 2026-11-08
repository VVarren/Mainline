import os
import subprocess
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from agentcommit.server import create_app
from agentcommit.tokens import create_token, revoke_token

SID = "11111111-2222-3333-4444-555555555555"
OTHER_SID = "99999999-2222-3333-4444-555555555555"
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
    (w / "README.md").write_text("hello\n")
    (w / "src" / "billing").mkdir(parents=True)
    (w / "src" / "billing" / "pay.py").write_text("pay = 1\n")
    (w / "src" / "billing2").mkdir()
    (w / "src" / "billing2" / "x.py").write_text("x = 1\n")
    git(w, "add", ".")
    git(w, "commit", "-q", "-m", "seed")
    root = tmp_path / "repos"
    root.mkdir()
    bare = root / "myapp.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(w), str(bare)], check=True,
                   env={**os.environ, **ENV_BASE})
    db = tmp_path / "data" / "server.db"
    client = TestClient(create_app(root, db, require_auth=True))
    return {"client": client, "db": db, "bare": bare, "root": root, "tmp": tmp_path,
            "main": git(bare, "rev-parse", "main").strip()}


def token(env, **kw):
    args = dict(repo="myapp", branches=["agent/*"], paths=[], actions=["read", "commit"])
    args.update(kw)
    return create_token(env["db"], **args)


def auth(s):
    return {"Authorization": f"Bearer {s}"}


def body(base, **over):
    b = {"branch": "agent/fix", "base": base,
         "ops": [{"write": "src/billing/new.py", "content": "n\n"}],
         "message": "Change", "provenance": {"model": "m", "session_id": SID}}
    b.update(over)
    return b


def post(env, s, b, repo="myapp", headers=None):
    h = auth(s) if s is not None else {}
    h.update(headers or {})
    return env["client"].post(f"/repos/{repo}/changes", json=b, headers=h)


def get(env, s, url, **params):
    return env["client"].get(url, params=params, headers=auth(s) if s is not None else {})


def assert_401(r):
    assert r.status_code == 401
    assert r.json()["detail"] == "invalid or expired token"
    assert r.headers.get("www-authenticate", "").lower().startswith("bearer")


# --- authentication ---

@pytest.mark.parametrize("url", [
    "/repos/myapp/tree", "/repos/myapp/file?path=README.md",
    "/repos/myapp/diff?a=main&b=main", "/repos/myapp/refs/main",
])
def test_reads_need_token(env, url):
    assert_401(env["client"].get(url))


def test_commit_needs_token(env):
    assert_401(post(env, None, body(env["main"])))


def test_401_before_body_validation(env):
    r = env["client"].post("/repos/myapp/changes", json={"junk": True})
    assert_401(r)


def test_401_before_repo_lookup(env):
    assert_401(env["client"].get("/repos/nope/tree"))


@pytest.mark.parametrize("header", [
    "Bearer", "Bearer ", "Basic abc", "Token ac_0123456789abcdef_x", "ac_0123456789abcdef_x",
    "Bearer ac_0123456789abcdef_wrong", "Bearer garbage",
])
def test_bad_headers(env, header):
    token(env)
    assert_401(env["client"].get("/repos/myapp/tree", headers={"Authorization": header}))


def test_scheme_case_insensitive(env):
    _, s = token(env)
    r = env["client"].get("/repos/myapp/tree", headers={"Authorization": f"bearer {s}"})
    assert r.status_code == 200


def test_expired(env):
    past = datetime.now(timezone.utc) - timedelta(hours=2)
    _, s = token(env, ttl_seconds=60, now=past)
    assert_401(get(env, s, "/repos/myapp/tree"))


def test_revoked(env):
    tok, s = token(env)
    assert get(env, s, "/repos/myapp/tree").status_code == 200
    revoke_token(env["db"], tok.id)
    assert_401(get(env, s, "/repos/myapp/tree"))


def test_revoking_one_token_keeps_others(env):
    a, sa = token(env)
    _, sb = token(env)
    revoke_token(env["db"], a.id)
    assert get(env, sb, "/repos/myapp/tree").status_code == 200


# --- repo scope ---

def test_wrong_repo_403(env):
    _, s = token(env, repo="other")
    assert get(env, s, "/repos/myapp/tree").status_code == 403


def test_wrong_repo_403_even_if_repo_missing(env):
    _, s = token(env, repo="other")
    assert get(env, s, "/repos/nope/tree").status_code == 403


def test_star_repo(env):
    _, s = token(env, repo="*")
    assert get(env, s, "/repos/myapp/tree").status_code == 200
    assert get(env, s, "/repos/nope/tree").status_code == 404


# --- read scope ---

def test_commit_only_token_cannot_read(env):
    _, s = token(env, actions=["commit"])
    for url in ["/repos/myapp/tree", "/repos/myapp/refs/main"]:
        assert get(env, s, url).status_code == 403
    assert get(env, s, "/repos/myapp/file", path="README.md").status_code == 403
    assert get(env, s, "/repos/myapp/diff", a="main", b="main").status_code == 403


def test_read_token_full_access(env):
    _, s = token(env, actions=["read"])
    assert get(env, s, "/repos/myapp/tree").status_code == 200
    assert get(env, s, "/repos/myapp/file", path="README.md").content == b"hello\n"
    assert get(env, s, "/repos/myapp/diff", a="main", b="main").status_code == 200
    assert get(env, s, "/repos/myapp/refs/main").json()["sha"] == env["main"]


def test_path_limited_file(env):
    _, s = token(env, paths=["src/billing"])
    assert get(env, s, "/repos/myapp/file", path="src/billing/pay.py").status_code == 200
    assert get(env, s, "/repos/myapp/file", path="README.md").status_code == 403
    assert get(env, s, "/repos/myapp/file", path="src/billing2/x.py").status_code == 403


def test_path_limited_tree(env):
    _, s = token(env, paths=["src/billing/"])
    r = get(env, s, "/repos/myapp/tree", path="src/billing")
    assert r.status_code == 200
    assert [e["name"] for e in r.json()["entries"]] == ["pay.py"]
    assert get(env, s, "/repos/myapp/tree").status_code == 403
    assert get(env, s, "/repos/myapp/tree", path="src").status_code == 403
    assert get(env, s, "/repos/myapp/tree", path="src/billing2").status_code == 403


def test_path_limited_diff_forbidden(env):
    _, s = token(env, paths=["src/billing"])
    assert get(env, s, "/repos/myapp/diff", a="main", b="main").status_code == 403


def test_path_limited_refs_ok(env):
    _, s = token(env, paths=["src/billing"])
    assert get(env, s, "/repos/myapp/refs/main").status_code == 200


def test_bad_path_still_400_for_full_token(env):
    _, s = token(env)
    assert get(env, s, "/repos/myapp/file", path="../etc/passwd").status_code == 400


def test_traversal_inside_prefix_still_400(env):
    _, s = token(env, paths=["src/billing"])
    r = get(env, s, "/repos/myapp/file", path="src/billing/../../README.md")
    assert r.status_code == 400


# --- commit scope ---

def test_commit_ok(env):
    _, s = token(env)
    r = post(env, s, body(env["main"]))
    assert r.status_code == 201, r.text


def test_read_only_token_cannot_commit(env):
    _, s = token(env, actions=["read"])
    r = post(env, s, body(env["main"]))
    assert r.status_code == 403
    assert git(env["bare"], "for-each-ref", "refs/heads/agent") == ""


def test_branch_out_of_scope(env):
    _, s = token(env, branches=["agent/billing/*"])
    assert post(env, s, body(env["main"], branch="agent/other")).status_code == 403
    assert post(env, s, body(env["main"], branch="agent/billing/fix")).status_code == 201


def test_star_branch_token_still_cannot_commit_main(env):
    _, s = token(env, branches=["*"])
    assert post(env, s, body(env["main"], branch="main")).status_code == 403


def test_op_path_out_of_scope(env):
    _, s = token(env, paths=["src/billing"])
    ok = post(env, s, body(env["main"], ops=[{"write": "src/billing/a.py", "content": "a"}]))
    assert ok.status_code == 201, ok.text
    for op in [{"write": "README.md", "content": "x"}, {"delete": "src/billing2/x.py"}]:
        r = post(env, s, body(env["main"], branch="agent/two", ops=[{"write": "src/billing/b.py", "content": "b"}, op]))
        assert r.status_code == 403
    assert git(env["bare"], "for-each-ref", "refs/heads/agent/two") == ""


def test_403_detail_does_not_leak_token(env):
    _, s = token(env, paths=["src/billing"])
    r = post(env, s, body(env["main"], ops=[{"write": "README.md", "content": "x"}]))
    assert r.status_code == 403
    assert s not in r.text
    assert s.split("_", 2)[2] not in r.text


def test_malformed_op_still_400(env):
    _, s = token(env, paths=["src/billing"])
    r = post(env, s, body(env["main"], ops=[{"write": 5, "content": "x"}]))
    assert r.status_code == 400


def test_session_binding(env):
    _, s = token(env, session_id=SID)
    assert post(env, s, body(env["main"])).status_code == 201
    other = body(env["main"], branch="agent/b", provenance={"model": "m", "session_id": OTHER_SID})
    assert post(env, s, other).status_code == 403


def test_unbound_token_any_session(env):
    _, s = token(env)
    b = body(env["main"], provenance={"model": "m", "session_id": OTHER_SID})
    assert post(env, s, b).status_code == 201


def test_idempotent_replay_needs_commit_scope(env):
    _, writer = token(env)
    _, reader = token(env, actions=["read"])
    first = post(env, writer, body(env["main"]), headers={"Idempotency-Key": "k1"})
    assert first.status_code == 201
    assert post(env, reader, body(env["main"]), headers={"Idempotency-Key": "k1"}).status_code == 403
    assert_401(post(env, None, body(env["main"]), headers={"Idempotency-Key": "k1"}))
    again = post(env, writer, body(env["main"]), headers={"Idempotency-Key": "k1"})
    assert again.json() == first.json()


def test_auth_off_by_default(tmp_path, env):
    client = TestClient(create_app(env["root"], env["db"]))
    assert client.get("/repos/myapp/tree").status_code == 200
