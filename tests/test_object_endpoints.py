import os
import subprocess

import pytest
from fastapi.testclient import TestClient

from agentcommit.server import create_app
from agentcommit.tokens import create_token

ENV_BASE = dict(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
BINARY = bytes(range(256)) * 2
IMMUTABLE = "public, max-age=31536000, immutable"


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
    (w / "src" / "pkg").mkdir(parents=True)
    (w / "src" / "pkg" / "mod.py").write_text("x = 1\n")
    (w / "data.bin").write_bytes(BINARY)
    (w / "é x.txt").write_text("unicode\n", encoding="utf-8")
    os.symlink("README.md", w / "link")
    git(w, "add", ".")
    # a submodule-style gitlink entry
    git(w, "update-index", "--add", "--cacheinfo", "160000,1111111111111111111111111111111111111111,vendor")
    git(w, "commit", "-q", "-m", "seed")
    git(w, "branch", "agent/x")
    root = tmp_path / "repos"
    root.mkdir()
    bare = root / "myapp.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(w), str(bare)], check=True,
                   env={**os.environ, **ENV_BASE})
    commit = git(bare, "rev-parse", "main").strip()
    tree = git(bare, "rev-parse", "main^{tree}").strip()
    db = tmp_path / "data" / "server.db"
    return {"root": root, "bare": bare, "db": db, "commit": commit, "tree": tree,
            "open": TestClient(create_app(root, db)),
            "auth": TestClient(create_app(root, db, require_auth=True))}


def sha_of(env, spec):
    return git(env["bare"], "rev-parse", spec).strip()


# --- commits ---

def test_commit(env):
    r = env["open"].get("/repos/myapp/commits/main")
    assert r.status_code == 200
    assert r.json() == {"sha": env["commit"], "tree": env["tree"]}
    assert "immutable" not in r.headers.get("cache-control", "")


def test_commit_by_sha_and_slash_branch(env):
    assert env["open"].get(f"/repos/myapp/commits/{env['commit']}").json()["tree"] == env["tree"]
    assert env["open"].get("/repos/myapp/commits/agent/x").json()["sha"] == env["commit"]


def test_commit_errors(env):
    assert env["open"].get("/repos/myapp/commits/nope").status_code == 404
    assert env["open"].get("/repos/myapp/commits/-all").status_code == 400
    assert env["open"].get("/repos/nope/commits/main").status_code == 404


# --- trees ---

def test_root_tree(env):
    r = env["open"].get(f"/repos/myapp/trees/{env['tree']}")
    assert r.status_code == 200
    assert r.headers["cache-control"] == IMMUTABLE
    d = r.json()
    assert d["sha"] == env["tree"]
    by = {e["name"]: e for e in d["entries"]}
    assert set(by) == {"README.md", "data.bin", "link", "src", "vendor", "é x.txt"}
    assert by["README.md"] == {"name": "README.md", "mode": "100644", "type": "blob",
                               "sha": sha_of(env, "main:README.md"), "size": 6}
    assert by["src"] == {"name": "src", "mode": "040000", "type": "tree",
                         "sha": sha_of(env, "main:src"), "size": None}
    assert by["link"]["mode"] == "120000" and by["link"]["type"] == "blob"
    assert by["vendor"] == {"name": "vendor", "mode": "160000", "type": "commit",
                            "sha": "1" * 40, "size": None}
    assert by["data.bin"]["size"] == len(BINARY)


def test_tree_order_matches_git(env):
    names = [e["name"] for e in env["open"].get(f"/repos/myapp/trees/{env['tree']}").json()["entries"]]
    out = subprocess.run(["git", "-C", str(env["bare"]), "ls-tree", "-z", "--name-only", env["tree"]],
                         capture_output=True).stdout.decode("utf-8")
    assert names == [n for n in out.split("\0") if n]


def test_nested_tree(env):
    src = sha_of(env, "main:src")
    d = env["open"].get(f"/repos/myapp/trees/{src}").json()
    assert [e["name"] for e in d["entries"]] == ["pkg"]


def test_tree_errors(env):
    blob = sha_of(env, "main:README.md")
    assert env["open"].get(f"/repos/myapp/trees/{blob}").status_code == 404         # wrong type
    assert env["open"].get(f"/repos/myapp/trees/{'0' * 40}").status_code == 404     # unknown
    assert env["open"].get("/repos/myapp/trees/abc").status_code == 400
    assert env["open"].get(f"/repos/myapp/trees/{env['tree'].upper()}").status_code == 400
    assert env["open"].get("/repos/myapp/trees/main").status_code == 400


# --- blobs ---

def test_blob(env):
    r = env["open"].get(f"/repos/myapp/blobs/{sha_of(env, 'main:README.md')}")
    assert r.status_code == 200
    assert r.content == b"hello\n"
    assert r.headers["content-type"] == "application/octet-stream"
    assert r.headers["cache-control"] == IMMUTABLE


def test_binary_and_unicode_blobs(env):
    assert env["open"].get(f"/repos/myapp/blobs/{sha_of(env, 'main:data.bin')}").content == BINARY
    assert env["open"].get(f"/repos/myapp/blobs/{sha_of(env, 'main:é x.txt')}").content == "unicode\n".encode()


def test_symlink_blob_is_target(env):
    assert env["open"].get(f"/repos/myapp/blobs/{sha_of(env, 'main:link')}").content == b"README.md"


def test_blob_errors(env):
    assert env["open"].get(f"/repos/myapp/blobs/{env['tree']}").status_code == 404
    assert env["open"].get(f"/repos/myapp/blobs/{env['commit']}").status_code == 404
    assert env["open"].get(f"/repos/myapp/blobs/{'0' * 40}").status_code == 404
    assert env["open"].get("/repos/myapp/blobs/xyz").status_code == 400


# --- auth ---

def tok(env, **kw):
    args = dict(repo="myapp", branches=["agent/*"], paths=[], actions=["read"])
    args.update(kw)
    return {"Authorization": f"Bearer {create_token(env['db'], **args)[1]}"}


def test_auth_required(env):
    assert env["auth"].get("/repos/myapp/commits/main").status_code == 401
    assert env["auth"].get(f"/repos/myapp/trees/{env['tree']}").status_code == 401


def test_read_token(env):
    h = tok(env)
    assert env["auth"].get("/repos/myapp/commits/main", headers=h).status_code == 200
    assert env["auth"].get(f"/repos/myapp/trees/{env['tree']}", headers=h).status_code == 200
    assert env["auth"].get(f"/repos/myapp/blobs/{sha_of(env, 'main:README.md')}", headers=h).status_code == 200


@pytest.mark.parametrize("kw", [dict(actions=["commit"]), dict(paths=["src"]), dict(repo="other")])
def test_forbidden_tokens(env, kw):
    h = tok(env, **kw)
    assert env["auth"].get("/repos/myapp/commits/main", headers=h).status_code == 403
    assert env["auth"].get(f"/repos/myapp/trees/{env['tree']}", headers=h).status_code == 403
    assert env["auth"].get(f"/repos/myapp/blobs/{sha_of(env, 'main:README.md')}", headers=h).status_code == 403
