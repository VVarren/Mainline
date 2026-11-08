import os
import subprocess

import pytest

from agentcommit.gitread import BadRequest, GitReadError, NotFound, diff, list_tree, read_file, resolve

ENV_BASE = dict(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
BINARY = bytes(range(256)) * 4


def git(repo, *args):
    env = dict(os.environ)
    env.update(ENV_BASE, GIT_AUTHOR_NAME="S", GIT_AUTHOR_EMAIL="s@e.x",
               GIT_COMMITTER_NAME="S", GIT_COMMITTER_EMAIL="s@e.x")
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True, encoding="utf-8", env=env).stdout


@pytest.fixture
def repo(tmp_path):
    w = tmp_path / "work"
    w.mkdir()
    git(w, "init", "-q", "-b", "main")
    (w / "README.md").write_text("hello\n")
    (w / "src").mkdir()
    (w / "src" / "app.py").write_text("print('app')\n")
    (w / "src" / "lib").mkdir()
    (w / "src" / "lib" / "util.py").write_text("x = 1\n")
    (w / "my dir").mkdir()
    (w / "my dir" / "héllo ✓.txt").write_text("unicode\n", encoding="utf-8")
    (w / "data.bin").write_bytes(BINARY)
    git(w, "add", ".")
    git(w, "commit", "-q", "-m", "first")
    first = git(w, "rev-parse", "HEAD").strip()
    (w / "README.md").write_text("hello world\n")
    git(w, "commit", "-q", "-am", "second")
    second = git(w, "rev-parse", "HEAD").strip()
    git(w, "branch", "agent/feature")
    bare = tmp_path / "repo.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(w), str(bare)], check=True,
                   env={**os.environ, **ENV_BASE})
    return {"path": bare, "first": first, "second": second}


def test_exception_hierarchy():
    assert issubclass(NotFound, GitReadError)
    assert issubclass(BadRequest, GitReadError)


# --- resolve ---

def test_resolve_branch(repo):
    assert resolve(repo["path"], "main") == repo["second"]


def test_resolve_slash_branch(repo):
    assert resolve(repo["path"], "agent/feature") == repo["second"]


def test_resolve_sha_and_short_sha(repo):
    assert resolve(repo["path"], repo["first"]) == repo["first"]
    assert resolve(repo["path"], repo["first"][:10]) == repo["first"]


def test_resolve_relative(repo):
    assert resolve(repo["path"], "main~1") == repo["first"]


@pytest.mark.parametrize("rev", ["nope", "0" * 40, "main:README.md"])
def test_resolve_unknown(repo, rev):
    with pytest.raises(NotFound):
        resolve(repo["path"], rev)


@pytest.mark.parametrize("rev", ["", "-all", "--output=/tmp/x", None, 5])
def test_resolve_bad(repo, rev):
    with pytest.raises(BadRequest):
        resolve(repo["path"], rev)


# --- list_tree ---

def test_list_root(repo):
    entries = list_tree(repo["path"], "main")
    assert [e["name"] for e in entries] == ["README.md", "data.bin", "my dir", "src"]
    by = {e["name"]: e for e in entries}
    assert by["README.md"] == {"name": "README.md", "path": "README.md", "type": "blob", "size": 12}
    assert by["src"] == {"name": "src", "path": "src", "type": "tree", "size": None}
    assert by["data.bin"]["size"] == len(BINARY)


def test_list_subdir(repo):
    entries = list_tree(repo["path"], "main", "src")
    assert entries == [
        {"name": "app.py", "path": "src/app.py", "type": "blob", "size": 13},
        {"name": "lib", "path": "src/lib", "type": "tree", "size": None},
    ]


def test_list_nested(repo):
    entries = list_tree(repo["path"], "main", "src/lib")
    assert [e["path"] for e in entries] == ["src/lib/util.py"]


def test_list_unicode_and_spaces(repo):
    entries = list_tree(repo["path"], "main", "my dir")
    assert entries == [{"name": "héllo ✓.txt", "path": "my dir/héllo ✓.txt",
                        "type": "blob", "size": len("unicode\n")}]


def test_list_at_old_rev(repo):
    entries = list_tree(repo["path"], repo["first"])
    assert next(e for e in entries if e["name"] == "README.md")["size"] == 6


def test_list_missing_path(repo):
    with pytest.raises(NotFound):
        list_tree(repo["path"], "main", "nope")


def test_list_file_path(repo):
    with pytest.raises(NotFound):
        list_tree(repo["path"], "main", "README.md")


def test_list_unknown_rev(repo):
    with pytest.raises(NotFound):
        list_tree(repo["path"], "nope")


@pytest.mark.parametrize("path", ["../x", "/src", "src/", ".git", "a//b"])
def test_list_bad_path(repo, path):
    with pytest.raises(BadRequest):
        list_tree(repo["path"], "main", path)


# --- read_file ---

def test_read_file(repo):
    assert read_file(repo["path"], "main", "src/app.py") == b"print('app')\n"


def test_read_file_old_rev(repo):
    assert read_file(repo["path"], repo["first"], "README.md") == b"hello\n"
    assert read_file(repo["path"], "main", "README.md") == b"hello world\n"


def test_read_binary(repo):
    assert read_file(repo["path"], "main", "data.bin") == BINARY


def test_read_unicode_path(repo):
    assert read_file(repo["path"], "main", "my dir/héllo ✓.txt") == "unicode\n".encode()


def test_read_missing(repo):
    with pytest.raises(NotFound):
        read_file(repo["path"], "main", "nope.txt")


def test_read_directory(repo):
    with pytest.raises(NotFound):
        read_file(repo["path"], "main", "src")


def test_read_unknown_rev(repo):
    with pytest.raises(NotFound):
        read_file(repo["path"], "nope", "README.md")


@pytest.mark.parametrize("path", ["", "../x", "/etc/passwd", ".git/config"])
def test_read_bad_path(repo, path):
    with pytest.raises(BadRequest):
        read_file(repo["path"], "main", path)


def test_read_bad_rev(repo):
    with pytest.raises(BadRequest):
        read_file(repo["path"], "-x", "README.md")


# --- diff ---

def test_diff(repo):
    out = diff(repo["path"], repo["first"], repo["second"])
    assert "diff --git a/README.md b/README.md" in out
    assert "-hello\n" in out
    assert "+hello world\n" in out


def test_diff_same_rev(repo):
    assert diff(repo["path"], "main", repo["second"]) == ""


def test_diff_unknown_rev(repo):
    with pytest.raises(NotFound):
        diff(repo["path"], "main", "nope")


def test_diff_bad_rev(repo):
    with pytest.raises(BadRequest):
        diff(repo["path"], "--stat", "main")
