import os
import subprocess
from pathlib import Path

import pytest

from agentcommit.gitwrite import OpError, build_commit

ENV_BASE = dict(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")


def git(repo, *args, input=None):
    env = dict(os.environ)
    env.update(
        ENV_BASE,
        GIT_AUTHOR_NAME="Seed", GIT_AUTHOR_EMAIL="seed@e.x",
        GIT_COMMITTER_NAME="Seed", GIT_COMMITTER_EMAIL="seed@e.x",
    )
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True, capture_output=True, text=True, env=env, input=input,
    ).stdout


@pytest.fixture
def bare(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    git(work, "init", "-q", "-b", "main")
    (work / "README.md").write_text("hello\n")
    (work / "src").mkdir()
    (work / "src" / "app.py").write_text("print('app')\n")
    git(work, "add", ".")
    git(work, "commit", "-q", "-m", "seed")
    bare = tmp_path / "repo.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(work), str(bare)], check=True,
                   env={**os.environ, **ENV_BASE})
    return bare


def head(bare):
    return git(bare, "rev-parse", "main").strip()


def files_at(bare, rev):
    return sorted(git(bare, "ls-tree", "-r", "--name-only", rev).split())


def show(bare, rev, path):
    return git(bare, "show", f"{rev}:{path}")


def build(bare, ops, base=None, message="Agent change"):
    return build_commit(bare, base or head(bare), ops, message, "Agent", "agent@e.x")


def leftover_indexes(bare):
    return [p.name for p in Path(bare).iterdir() if p.name.startswith("agentcommit-index-")]


# --- happy paths ---

def test_write_new_nested_file(bare):
    base = head(bare)
    sha = build(bare, [{"write": "a/b/c.py", "content": "x = 1\n"}])
    assert len(sha) == 40
    assert show(bare, sha, "a/b/c.py") == "x = 1\n"
    assert files_at(bare, sha) == ["README.md", "a/b/c.py", "src/app.py"]
    assert git(bare, "rev-parse", f"{sha}^").strip() == base


def test_overwrite_existing_file(bare):
    sha = build(bare, [{"write": "README.md", "content": "changed\n"}])
    assert show(bare, sha, "README.md") == "changed\n"
    assert show(bare, sha, "src/app.py") == "print('app')\n"


def test_delete_file(bare):
    sha = build(bare, [{"delete": "src/app.py"}])
    assert files_at(bare, sha) == ["README.md"]


def test_multiple_ops(bare):
    sha = build(bare, [
        {"write": "new.txt", "content": "n\n"},
        {"delete": "README.md"},
    ])
    assert files_at(bare, sha) == ["new.txt", "src/app.py"]


def test_unicode_content(bare):
    sha = build(bare, [{"write": "u.txt", "content": "héllo ✓\n"}])
    raw = subprocess.run(["git", "-C", str(bare), "cat-file", "blob", f"{sha}:u.txt"],
                         check=True, capture_output=True).stdout
    assert raw == "héllo ✓\n".encode("utf-8")


def test_message_and_author(bare):
    sha = build(bare, [{"write": "x", "content": "1"}], message="Fix token refresh\n\nBody line")
    assert git(bare, "log", "-1", "--format=%B", sha).strip() == "Fix token refresh\n\nBody line"
    assert git(bare, "log", "-1", "--format=%an <%ae>", sha).strip() == "Agent <agent@e.x>"
    assert git(bare, "log", "-1", "--format=%cn <%ce>", sha).strip() == "Agent <agent@e.x>"


def test_branch_not_moved(bare):
    before = head(bare)
    refs_before = git(bare, "for-each-ref")
    build(bare, [{"write": "x", "content": "1"}])
    assert head(bare) == before
    assert git(bare, "for-each-ref") == refs_before


def test_base_can_be_branch_name(bare):
    base = head(bare)
    sha = build(bare, [{"write": "x", "content": "1"}], base="main")
    assert git(bare, "rev-parse", f"{sha}^").strip() == base


def test_base_on_older_commit(bare):
    first = head(bare)
    second = build(bare, [{"write": "x", "content": "1"}])
    third = build(bare, [{"write": "y", "content": "2"}], base=second)
    assert git(bare, "rev-parse", f"{third}^").strip() == second
    assert files_at(bare, third) == ["README.md", "src/app.py", "x", "y"]
    assert files_at(bare, first) == ["README.md", "src/app.py"]


# --- same path twice: last op wins ---

def test_same_path_last_write_wins(bare):
    sha = build(bare, [
        {"write": "f.txt", "content": "one\n"},
        {"write": "f.txt", "content": "two\n"},
    ])
    assert show(bare, sha, "f.txt") == "two\n"


def test_write_then_delete(bare):
    sha = build(bare, [{"write": "f.txt", "content": "one\n"}, {"delete": "f.txt"}])
    assert "f.txt" not in files_at(bare, sha)


def test_delete_then_write(bare):
    sha = build(bare, [{"delete": "README.md"}, {"write": "README.md", "content": "back\n"}])
    assert show(bare, sha, "README.md") == "back\n"


# --- errors ---

def test_op_error_is_value_error():
    assert issubclass(OpError, ValueError)


def test_delete_missing_file(bare):
    with pytest.raises(OpError):
        build(bare, [{"delete": "nope.txt"}])


def test_delete_directory(bare):
    with pytest.raises(OpError):
        build(bare, [{"delete": "src"}])


@pytest.mark.parametrize("path", [
    "/etc/passwd", "../x", "a/../b", "a/./b", "./a", "", "a//b", "a/",
    ".git/config", "sub/.git/hooks/x", ".GIT/config", "a\\b", "a\x00b",
])
def test_unsafe_paths_rejected(bare, path):
    with pytest.raises(OpError):
        build(bare, [{"write": path, "content": "x"}])
    with pytest.raises(OpError):
        build(bare, [{"delete": path}])


def test_unknown_base(bare):
    with pytest.raises(OpError):
        build(bare, [{"write": "x", "content": "1"}], base="0" * 40)
    with pytest.raises(OpError):
        build(bare, [{"write": "x", "content": "1"}], base="no-such-branch")


def test_base_starting_with_dash(bare):
    with pytest.raises(OpError):
        build(bare, [{"write": "x", "content": "1"}], base="--all")


def test_empty_ops(bare):
    with pytest.raises(OpError):
        build(bare, [])


def test_empty_message(bare):
    with pytest.raises(OpError):
        build(bare, [{"write": "x", "content": "1"}], message="   ")


@pytest.mark.parametrize("op", [
    {},
    {"write": "x"},
    {"write": "x", "content": 5},
    {"write": "x", "content": "1", "delete": "y"},
    {"rename": "x"},
    {"write": 3, "content": "1"},
    "write x",
])
def test_malformed_ops(bare, op):
    with pytest.raises(OpError):
        build(bare, [op])


def test_file_to_directory_conflict(bare):
    with pytest.raises(OpError):
        build(bare, [{"write": "README.md/x", "content": "1"}])


def test_directory_to_file_conflict(bare):
    with pytest.raises(OpError):
        build(bare, [{"write": "src", "content": "1"}])


def test_invalid_op_writes_nothing_to_refs(bare):
    before = git(bare, "for-each-ref")
    with pytest.raises(OpError):
        build(bare, [{"write": "ok.txt", "content": "1"}, {"write": "../bad", "content": "1"}])
    assert git(bare, "for-each-ref") == before


# --- temp index cleanup ---

def test_temp_index_removed_on_success(bare):
    build(bare, [{"write": "x", "content": "1"}])
    assert leftover_indexes(bare) == []
    assert not (Path(bare) / "index").exists()


def test_temp_index_removed_on_failure(bare):
    with pytest.raises(OpError):
        build(bare, [{"write": "x", "content": "1"}, {"delete": "missing"}])
    with pytest.raises(OpError):
        build(bare, [{"write": "README.md/x", "content": "1"}])
    assert leftover_indexes(bare) == []


# --- non-ASCII paths ---

def test_unicode_path_write_and_delete(bare):
    first = build(bare, [{"write": "ü dir/é.txt", "content": "hi\n"}])
    assert "ü dir/é.txt" in git(bare, "-c", "core.quotePath=false", "ls-tree", "-r", "--name-only", first)
    second = build(bare, [{"delete": "ü dir/é.txt"}], base=first)
    assert files_at(bare, second) == ["README.md", "src/app.py"]
