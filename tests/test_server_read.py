import os
import subprocess

import pytest
from fastapi.testclient import TestClient

from agentcommit.server import create_app

SID = "11111111-2222-3333-4444-555555555555"
ENV_BASE = dict(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
BINARY = bytes(range(256)) * 3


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
    (w / "src").mkdir()
    (w / "src" / "app.py").write_text("print('app')\n")
    (w / "data.bin").write_bytes(BINARY)
    git(w, "add", ".")
    git(w, "commit", "-q", "-m", "first")
    first = git(w, "rev-parse", "HEAD").strip()
    (w / "README.md").write_text("hello world\n")
    git(w, "commit", "-q", "-am", "second")
    second = git(w, "rev-parse", "HEAD").strip()
    git(w, "branch", "agent/feature", first)
    root = tmp_path / "repos"
    root.mkdir()
    bare = root / "myapp.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(w), str(bare)], check=True,
                   env={**os.environ, **ENV_BASE})
    client = TestClient(create_app(root, tmp_path / "p.db"))
    return {"client": client, "bare": bare, "first": first, "second": second}


def get(env, url, **params):
    return env["client"].get(url, params=params)


# --- tree ---

def test_tree_root_default_rev(env):
    r = get(env, "/repos/myapp/tree")
    assert r.status_code == 200
    data = r.json()
    assert data["rev"] == env["second"]
    assert data["path"] == ""
    assert [e["name"] for e in data["entries"]] == ["README.md", "data.bin", "src"]
    readme = data["entries"][0]
    assert readme == {"name": "README.md", "path": "README.md", "type": "blob", "size": 12}


def test_tree_subdir_and_rev(env):
    r = get(env, "/repos/myapp/tree", rev=env["first"], path="src")
    assert r.status_code == 200
    data = r.json()
    assert data["rev"] == env["first"]
    assert data["path"] == "src"
    assert data["entries"] == [{"name": "app.py", "path": "src/app.py", "type": "blob", "size": 13}]


def test_tree_slash_branch(env):
    r = get(env, "/repos/myapp/tree", rev="agent/feature")
    assert r.json()["rev"] == env["first"]


def test_tree_missing_path(env):
    assert get(env, "/repos/myapp/tree", path="nope").status_code == 404


def test_tree_unknown_rev(env):
    assert get(env, "/repos/myapp/tree", rev="nope").status_code == 404


def test_tree_bad_path(env):
    r = get(env, "/repos/myapp/tree", path="../etc")
    assert r.status_code == 400
    assert "detail" in r.json()


def test_tree_bad_rev(env):
    assert get(env, "/repos/myapp/tree", rev="--all").status_code == 400


# --- file ---

def test_file(env):
    r = get(env, "/repos/myapp/file", path="src/app.py")
    assert r.status_code == 200
    assert r.content == b"print('app')\n"
    assert r.headers["content-type"] == "application/octet-stream"
    assert r.headers["x-commit-sha"] == env["second"]


def test_file_old_rev(env):
    r = get(env, "/repos/myapp/file", rev=env["first"], path="README.md")
    assert r.content == b"hello\n"
    assert r.headers["x-commit-sha"] == env["first"]


def test_file_binary_roundtrip(env):
    r = get(env, "/repos/myapp/file", path="data.bin")
    assert r.status_code == 200
    assert r.content == BINARY


def test_file_missing(env):
    assert get(env, "/repos/myapp/file", path="nope.txt").status_code == 404


def test_file_directory(env):
    assert get(env, "/repos/myapp/file", path="src").status_code == 404


def test_file_bad_path(env):
    assert get(env, "/repos/myapp/file", path="/etc/passwd").status_code == 400


def test_file_path_required(env):
    assert get(env, "/repos/myapp/file").status_code == 422


# --- diff ---

def test_diff(env):
    r = get(env, "/repos/myapp/diff", a=env["first"], b=env["second"])
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/plain")
    assert "-hello\n" in r.text
    assert "+hello world\n" in r.text


def test_diff_branches(env):
    r = get(env, "/repos/myapp/diff", a="agent/feature", b="main")
    assert "+hello world\n" in r.text


def test_diff_identical(env):
    r = get(env, "/repos/myapp/diff", a="main", b=env["second"])
    assert r.status_code == 200
    assert r.text == ""


def test_diff_unknown_rev(env):
    assert get(env, "/repos/myapp/diff", a="main", b="nope").status_code == 404


def test_diff_bad_rev(env):
    assert get(env, "/repos/myapp/diff", a="--stat", b="main").status_code == 400


def test_diff_params_required(env):
    assert get(env, "/repos/myapp/diff", a="main").status_code == 422


# --- refs ---

def test_ref_main(env):
    r = get(env, "/repos/myapp/refs/main")
    assert r.status_code == 200
    assert r.json() == {"branch": "main", "sha": env["second"]}


def test_ref_slash_branch(env):
    r = get(env, "/repos/myapp/refs/agent/feature")
    assert r.status_code == 200
    assert r.json() == {"branch": "agent/feature", "sha": env["first"]}


def test_ref_missing(env):
    r = get(env, "/repos/myapp/refs/agent/nope")
    assert r.status_code == 404
    assert r.json()["detail"] != "Not Found"


def test_ref_invalid_name(env):
    assert get(env, "/repos/myapp/refs/bad..name").status_code == 400


# --- unknown repo on every endpoint ---

@pytest.mark.parametrize("url", [
    "/repos/nope/tree",
    "/repos/nope/file?path=README.md",
    "/repos/nope/diff?a=main&b=main",
    "/repos/nope/refs/main",
    "/repos/.hidden/tree",
])
def test_unknown_repo(env, url):
    r = env["client"].get(url)
    assert r.status_code == 404
    # the route exists and reports the repo, not FastAPI's generic "Not Found"
    assert r.json()["detail"] != "Not Found"


# --- end to end: read base, commit, read back ---

def test_read_commit_read(env):
    base = get(env, "/repos/myapp/refs/main").json()["sha"]
    r = env["client"].post("/repos/myapp/changes", json={
        "branch": "agent/e2e",
        "base": base,
        "ops": [{"write": "src/new.py", "content": "y = 2\n"}],
        "message": "Add new.py",
        "provenance": {"model": "claude-opus-5-5", "session_id": SID},
    })
    assert r.status_code == 201, r.text
    sha = r.json()["sha"]
    assert get(env, "/repos/myapp/refs/agent/e2e").json()["sha"] == sha
    f = get(env, "/repos/myapp/file", rev="agent/e2e", path="src/new.py")
    assert f.content == b"y = 2\n"
    assert f.headers["x-commit-sha"] == sha
    names = [e["name"] for e in get(env, "/repos/myapp/tree", rev="agent/e2e", path="src").json()["entries"]]
    assert names == ["app.py", "new.py"]
    d = get(env, "/repos/myapp/diff", a="main", b="agent/e2e")
    assert "+y = 2\n" in d.text
