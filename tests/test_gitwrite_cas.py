import os
import subprocess

import pytest

from agentcommit import gitwrite
from agentcommit.gitwrite import ChangeResult, OpError, apply_change, update_branch

ENV_BASE = dict(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
ZERO = "0" * 40


def git(repo, *args):
    env = dict(os.environ)
    env.update(
        ENV_BASE,
        GIT_AUTHOR_NAME="Seed", GIT_AUTHOR_EMAIL="seed@e.x",
        GIT_COMMITTER_NAME="Seed", GIT_COMMITTER_EMAIL="seed@e.x",
    )
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=env
    ).stdout


@pytest.fixture
def bare(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    git(work, "init", "-q", "-b", "main")
    (work / "README.md").write_text("line1\nline2\nline3\n")
    (work / "other.txt").write_text("other\n")
    git(work, "add", ".")
    git(work, "commit", "-q", "-m", "seed")
    bare = tmp_path / "repo.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(work), str(bare)], check=True,
                   env={**os.environ, **ENV_BASE})
    return bare


def tip(bare, branch="main"):
    return git(bare, "rev-parse", f"refs/heads/{branch}").strip()


def exists(bare, branch):
    r = subprocess.run(["git", "-C", str(bare), "rev-parse", "--verify", "--quiet",
                        f"refs/heads/{branch}"], capture_output=True)
    return r.returncode == 0


def show(bare, rev, path):
    return git(bare, "show", f"{rev}:{path}")


def parents(bare, sha):
    return git(bare, "log", "-1", "--format=%P", sha).split()


def apply(bare, branch, base, ops, message="Agent change"):
    return apply_change(bare, branch, base, ops, message, "Agent", "agent@e.x")


def advance(bare, branch, ops):
    """Simulate another writer landing a commit on ``branch``."""
    old = tip(bare, branch)
    new = gitwrite.build_commit(bare, old, ops, "Other writer", "Other", "o@e.x")
    git(bare, "update-ref", f"refs/heads/{branch}", new, old)
    return new


# --- update_branch ---

def test_update_branch_success(bare):
    old = tip(bare)
    new = gitwrite.build_commit(bare, old, [{"write": "x", "content": "1"}], "m", "A", "a@e.x")
    assert update_branch(bare, "main", new, old) is True
    assert tip(bare) == new


def test_update_branch_mismatch_returns_false(bare):
    old = tip(bare)
    new = gitwrite.build_commit(bare, old, [{"write": "x", "content": "1"}], "m", "A", "a@e.x")
    assert update_branch(bare, "main", new, new) is False
    assert tip(bare) == old


def test_update_branch_create_new(bare):
    old = tip(bare)
    assert update_branch(bare, "agent/new", old, None) is True
    assert tip(bare, "agent/new") == old


def test_update_branch_create_existing_fails(bare):
    old = tip(bare)
    new = gitwrite.build_commit(bare, old, [{"write": "x", "content": "1"}], "m", "A", "a@e.x")
    assert update_branch(bare, "main", new, None) is False
    assert tip(bare) == old


@pytest.mark.parametrize("name", ["", "bad..name", "has space", "-x", "a~b", "ends.lock", "a:b"])
def test_update_branch_invalid_name(bare, name):
    with pytest.raises(OpError):
        update_branch(bare, name, tip(bare), None)


# --- apply_change: fast path ---

def test_fast_path_commit(bare):
    base = tip(bare)
    res = apply(bare, "main", base, [{"write": "new.txt", "content": "n\n"}])
    assert isinstance(res, ChangeResult)
    assert res.status == "committed"
    assert res.conflicts == []
    assert tip(bare) == res.sha
    assert parents(bare, res.sha) == [base]
    assert show(bare, res.sha, "new.txt") == "n\n"


def test_new_branch_created_from_base(bare):
    base = tip(bare)
    res = apply(bare, "agent/fix", base, [{"write": "f.txt", "content": "f\n"}])
    assert res.status == "committed"
    assert tip(bare, "agent/fix") == res.sha
    assert parents(bare, res.sha) == [base]
    assert tip(bare) == base  # main untouched


def test_existing_agent_branch_fast_path(bare):
    base = tip(bare)
    first = apply(bare, "agent/fix", base, [{"write": "a", "content": "1"}])
    second = apply(bare, "agent/fix", first.sha, [{"write": "b", "content": "2"}])
    assert second.status == "committed"
    assert parents(bare, second.sha) == [first.sha]


# --- apply_change: stale base ---

def test_stale_base_clean_merge(bare):
    base = tip(bare)
    other = advance(bare, "main", [{"write": "other.txt", "content": "changed\n"}])
    res = apply(bare, "main", base, [{"write": "new.txt", "content": "n\n"}])
    assert res.status == "merged"
    assert res.conflicts == []
    assert tip(bare) == res.sha
    ps = parents(bare, res.sha)
    assert len(ps) == 2
    assert ps[0] == other
    # second parent is the agent's own commit, built on the stale base
    assert parents(bare, ps[1]) == [base]
    assert show(bare, ps[1], "new.txt") == "n\n"
    # merged tree has both changes
    assert show(bare, res.sha, "new.txt") == "n\n"
    assert show(bare, res.sha, "other.txt") == "changed\n"


def test_stale_base_conflict(bare):
    base = tip(bare)
    other = advance(bare, "main", [{"write": "README.md", "content": "line1\nTHEIRS\nline3\n"}])
    res = apply(bare, "main", base, [{"write": "README.md", "content": "line1\nOURS\nline3\n"}])
    assert res.status == "conflict"
    assert res.sha is None
    assert res.conflicts == ["README.md"]
    assert tip(bare) == other


def test_conflict_lists_each_path_once_sorted(bare):
    base = tip(bare)
    other = advance(bare, "main", [
        {"write": "README.md", "content": "THEIRS\n"},
        {"write": "other.txt", "content": "THEIRS\n"},
    ])
    res = apply(bare, "main", base, [
        {"write": "README.md", "content": "OURS\n"},
        {"write": "other.txt", "content": "OURS\n"},
    ])
    assert res.status == "conflict"
    assert res.conflicts == ["README.md", "other.txt"]
    assert tip(bare) == other


# --- apply_change: concurrent writers ---

def test_cas_race_retries_and_merges(bare, monkeypatch):
    base = tip(bare)
    real_update = gitwrite.update_branch
    calls = {"n": 0}

    def racing_update(repo, branch, new_sha, expected_old):
        calls["n"] += 1
        if calls["n"] == 1:
            # another writer lands just before our CAS
            advance(bare, "main", [{"write": "other.txt", "content": "raced\n"}])
        return real_update(repo, branch, new_sha, expected_old)

    monkeypatch.setattr(gitwrite, "update_branch", racing_update)
    res = apply(bare, "main", base, [{"write": "new.txt", "content": "n\n"}])
    assert res.status == "merged"
    assert calls["n"] == 2
    assert tip(bare) == res.sha
    assert show(bare, res.sha, "other.txt") == "raced\n"
    assert show(bare, res.sha, "new.txt") == "n\n"


def test_retry_exhausted(bare, monkeypatch):
    base = tip(bare)
    calls = {"n": 0}

    def always_lose(repo, branch, new_sha, expected_old):
        calls["n"] += 1
        return False

    monkeypatch.setattr(gitwrite, "update_branch", always_lose)
    res = apply(bare, "main", base, [{"write": "new.txt", "content": "n\n"}])
    assert res.status == "retry_exhausted"
    assert res.sha is None
    assert calls["n"] == 3
    assert tip(bare) == base


def test_max_attempts_param(bare, monkeypatch):
    calls = {"n": 0}

    def always_lose(*a):
        calls["n"] += 1
        return False

    monkeypatch.setattr(gitwrite, "update_branch", always_lose)
    res = apply_change(bare, "main", tip(bare), [{"write": "x", "content": "1"}],
                       "m", "A", "a@e.x", max_attempts=5)
    assert res.status == "retry_exhausted"
    assert calls["n"] == 5


# --- apply_change: errors ---

def test_invalid_branch_name(bare):
    before = git(bare, "for-each-ref")
    with pytest.raises(OpError):
        apply(bare, "bad..name", tip(bare), [{"write": "x", "content": "1"}])
    assert git(bare, "for-each-ref") == before


def test_bad_op_changes_nothing(bare):
    before = git(bare, "for-each-ref")
    with pytest.raises(OpError):
        apply(bare, "main", tip(bare), [{"delete": "missing.txt"}])
    with pytest.raises(OpError):
        apply(bare, "agent/x", tip(bare), [{"write": "../x", "content": "1"}])
    assert git(bare, "for-each-ref") == before
    assert not exists(bare, "agent/x")


def test_conflict_paths_not_quoted(bare):
    base = tip(bare)
    advance(bare, "main", [{"write": "dir é/ü x.txt", "content": "THEIRS\n"}])
    res = apply(bare, "main", base, [{"write": "dir é/ü x.txt", "content": "OURS\n"}])
    assert res.status == "conflict"
    assert res.conflicts == ["dir é/ü x.txt"]
