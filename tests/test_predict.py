import os
import subprocess

import pytest

from agentcommit.gitwrite import build_commit
from agentcommit.predict import changed_paths, overlapping_branches

ENV_BASE = dict(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")


def git(repo, *args):
    env = dict(os.environ)
    env.update(ENV_BASE, GIT_AUTHOR_NAME="S", GIT_AUTHOR_EMAIL="s@e.x",
               GIT_COMMITTER_NAME="S", GIT_COMMITTER_EMAIL="s@e.x")
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True, encoding="utf-8", env=env).stdout


def commit_on(bare, branch, ops, base=None):
    parent = base or git(bare, "rev-parse", f"refs/heads/{branch}").strip()
    sha = build_commit(bare, parent, ops, f"change {branch}", "A", "a@e.x")
    git(bare, "update-ref", f"refs/heads/{branch}", sha)
    return sha


@pytest.fixture
def bare(tmp_path):
    w = tmp_path / "work"
    w.mkdir()
    git(w, "init", "-q", "-b", "main")
    (w / "README.md").write_text("hi\n")
    (w / "src" / "billing").mkdir(parents=True)
    (w / "src" / "billing" / "pay.py").write_text("pay\n")
    (w / "src" / "auth.py").write_text("auth\n")
    git(w, "add", ".")
    git(w, "commit", "-q", "-m", "seed")
    b = tmp_path / "repo.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(w), str(b)], check=True,
                   env={**os.environ, **ENV_BASE})
    main = git(b, "rev-parse", "main").strip()
    # agent/billing changes billing; agent/auth changes auth + docs; agent/idle has no changes
    commit_on(b, "agent/billing", [{"write": "src/billing/pay.py", "content": "pay2\n"},
                                   {"write": "src/billing/new.py", "content": "n\n"}], base=main)
    commit_on(b, "agent/auth", [{"write": "src/auth.py", "content": "auth2\n"},
                                {"write": "docs/auth.md", "content": "d\n"}], base=main)
    git(b, "update-ref", "refs/heads/agent/idle", main)
    git(b, "update-ref", "refs/heads/feature/human", commit_on_detached(b, main))
    return b


def commit_on_detached(b, main):
    return build_commit(b, main, [{"write": "src/billing/pay.py", "content": "human\n"}], "human", "H", "h@e.x")


# --- changed_paths ---

def test_changed_paths(bare):
    assert changed_paths(bare, "agent/billing") == ["src/billing/new.py", "src/billing/pay.py"]
    assert changed_paths(bare, "agent/auth") == ["docs/auth.md", "src/auth.py"]
    assert changed_paths(bare, "agent/idle") == []


def test_changed_paths_ignores_main_moving(bare):
    commit_on(bare, "main", [{"write": "README.md", "content": "moved\n"}])
    assert changed_paths(bare, "agent/billing") == ["src/billing/new.py", "src/billing/pay.py"]


def test_changed_paths_deletion(bare):
    commit_on(bare, "agent/auth", [{"delete": "README.md"}])
    assert "README.md" in changed_paths(bare, "agent/auth")


def test_changed_paths_bad_input(bare):
    for args in [("agent/nope",), ("-x",), ("",), ("agent/billing", "nope"), ("agent/billing", "--all")]:
        with pytest.raises(ValueError):
            changed_paths(bare, *args)


# --- overlapping_branches ---

def test_file_overlap(bare):
    assert overlapping_branches(bare, ["src/billing/pay.py"]) == [
        {"branch": "agent/billing", "paths": ["src/billing/pay.py"]},
    ]


def test_folder_overlap(bare):
    assert overlapping_branches(bare, ["src/billing/"]) == [
        {"branch": "agent/billing", "paths": ["src/billing/new.py", "src/billing/pay.py"]},
    ]


def test_parent_folder_matches_several_branches(bare):
    assert overlapping_branches(bare, ["src"]) == [
        {"branch": "agent/auth", "paths": ["src/auth.py"]},
        {"branch": "agent/billing", "paths": ["src/billing/new.py", "src/billing/pay.py"]},
    ]


def test_whole_repo(bare):
    result = overlapping_branches(bare, [""])
    assert [r["branch"] for r in result] == ["agent/auth", "agent/billing"]
    assert result[0]["paths"] == ["docs/auth.md", "src/auth.py"]


def test_several_paths(bare):
    result = overlapping_branches(bare, ["docs/auth.md", "src/billing/new.py"])
    assert result == [
        {"branch": "agent/auth", "paths": ["docs/auth.md"]},
        {"branch": "agent/billing", "paths": ["src/billing/new.py"]},
    ]


def test_no_overlap(bare):
    assert overlapping_branches(bare, ["README.md"]) == []
    assert overlapping_branches(bare, ["src/billing2"]) == []


def test_non_agent_branches_ignored(bare):
    # feature/human also changes src/billing/pay.py but is not an agent branch
    assert [r["branch"] for r in overlapping_branches(bare, ["src/billing/pay.py"])] == ["agent/billing"]


def test_exclude_branch(bare):
    assert overlapping_branches(bare, ["src/billing"], exclude_branch="agent/billing") == []
    assert len(overlapping_branches(bare, ["src"], exclude_branch="agent/billing")) == 1


def test_merged_branch_no_overlap(bare):
    tip = git(bare, "rev-parse", "agent/billing").strip()
    git(bare, "update-ref", "refs/heads/main", tip)  # fast-forward main to include it
    assert overlapping_branches(bare, ["src/billing"]) == []


def test_non_ascii_paths(bare):
    main = git(bare, "rev-parse", "main").strip()
    commit_on(bare, "agent/uni", [{"write": "docs/é x.md", "content": "u\n"}], base=main)
    assert changed_paths(bare, "agent/uni") == ["docs/é x.md"]
    assert overlapping_branches(bare, ["docs/é x.md"]) == [{"branch": "agent/uni", "paths": ["docs/é x.md"]}]


def test_nested_agent_branch_names(bare):
    main = git(bare, "rev-parse", "main").strip()
    commit_on(bare, "agent/team/x", [{"write": "src/auth.py", "content": "x\n"}], base=main)
    assert [r["branch"] for r in overlapping_branches(bare, ["src/auth.py"])] == ["agent/auth", "agent/team/x"]


@pytest.mark.parametrize("paths", [[], ["../x"], ["/abs"], [".git"], "src", [5]])
def test_bad_paths(bare, paths):
    with pytest.raises(ValueError):
        overlapping_branches(bare, paths)


def test_missing_base(bare):
    with pytest.raises(ValueError):
        overlapping_branches(bare, ["src"], base="nope")
