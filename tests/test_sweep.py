import os
import subprocess

import pytest

from agentcommit import cli, mergequeue
from agentcommit.gitwrite import build_commit
from agentcommit.policy import Policy, approvals
from agentcommit.review import sweep

ENV_BASE = dict(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")


def git(repo, *args):
    env = dict(os.environ)
    env.update(ENV_BASE, GIT_AUTHOR_NAME="S", GIT_AUTHOR_EMAIL="s@e.x",
               GIT_COMMITTER_NAME="S", GIT_COMMITTER_EMAIL="s@e.x")
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True, encoding="utf-8", env=env).stdout


def branch(bare, name, ops, message, base=None):
    parent = base or git(bare, "rev-parse", "main").strip()
    sha = build_commit(bare, parent, ops, message, "A", "a@e.x")
    git(bare, "update-ref", f"refs/heads/{name}", sha)
    return sha


@pytest.fixture
def env(tmp_path):
    w = tmp_path / "work"
    w.mkdir()
    git(w, "init", "-q", "-b", "main")
    (w / "README.md").write_text("hello\n")
    git(w, "add", ".")
    git(w, "commit", "-q", "-m", "seed")
    root = tmp_path / "repos"
    root.mkdir()
    bare = root / "myapp.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(w), str(bare)], check=True,
                   env={**os.environ, **ENV_BASE})
    shas = {
        "agent/docs": branch(bare, "agent/docs", [{"write": "README.md", "content": "hi\n"}],
                             "Docs\n\nSession-Id: s-docs\nTests: passed\n"),
        "agent/docs-untested": branch(bare, "agent/docs-untested", [{"write": "docs/a.md", "content": "a\n"}], "Docs"),
        "agent/billing-docs": branch(bare, "agent/billing-docs", [{"write": "billing/README.md", "content": "b\n"}],
                                     "Billing docs\n\nTests: passed\n"),
        "agent/code": branch(bare, "agent/code", [{"write": "src/app.py", "content": "x\n"}], "Code\n\nTests: passed\n"),
    }
    return {"root": root, "bare": bare, "db": tmp_path / "data" / "server.db", "shas": shas}


def run(env, **kw):
    return sweep(env["bare"], env["db"], "myapp", **kw)


def test_sweep_queues_only_auto_approvable(env):
    assert run(env) == ["agent/docs"]
    entries = mergequeue.list_entries(env["db"], "myapp")
    assert [(e.branch, e.sha, e.session_id) for e in entries] == [("agent/docs", env["shas"]["agent/docs"], "s-docs")]
    assert approvals(env["db"], "myapp", "agent/docs", env["shas"]["agent/docs"]) == ["policy:auto"]


def test_sweep_idempotent(env):
    run(env)
    assert run(env) == []
    assert len(mergequeue.list_entries(env["db"], "myapp")) == 1


def test_rejected_sha_not_requeued(env):
    run(env)
    e = mergequeue.list_entries(env["db"], "myapp")[0]
    mergequeue.next_batch(env["db"], "myapp", 1)
    mergequeue.finish(env["db"], e.id, status="rejected")
    assert run(env) == []


def test_new_commit_requeues(env):
    run(env)
    e = mergequeue.list_entries(env["db"], "myapp")[0]
    mergequeue.next_batch(env["db"], "myapp", 1)
    mergequeue.finish(env["db"], e.id, status="rejected")
    branch(env["bare"], "agent/docs", [{"write": "README.md", "content": "hi again\n"}],
           "Docs again\n\nTests: passed\n", base=env["shas"]["agent/docs"])
    assert run(env) == ["agent/docs"]


def test_custom_policy(env):
    assert run(env, policy=Policy(docs_patterns=("*.md", "docs/"), two_approval_patterns=())) == \
        ["agent/billing-docs", "agent/docs"]


def test_empty_repo_nothing(env, tmp_path):
    git(env["bare"], "update-ref", "-d", "refs/heads/agent/docs")
    assert run(env) == []


# --- CLI ---

def cmd(capsys, env, repo="myapp"):
    code = cli.main(["review", "sweep", "--repos-root", str(env["root"]), "--db", str(env["db"]), "--repo", repo])
    out, err = capsys.readouterr()
    return code, out, err


def test_cli(capsys, env):
    code, out, _ = cmd(capsys, env)
    assert code == 0
    assert out.strip().splitlines() == ["queued agent/docs"]
    code, out, _ = cmd(capsys, env)
    assert code == 0 and out == ""


def test_cli_unknown_repo(capsys, env):
    code, out, err = cmd(capsys, env, repo="nope")
    assert code == 1 and out == "" and err.startswith("agentcommit: ")


def test_branch_still_queued_at_older_commit_is_skipped(env):
    run(env)                                   # agent/docs queued at its first commit
    branch(env["bare"], "agent/docs", [{"write": "README.md", "content": "newer\n"}],
           "Docs newer\n\nTests: passed\n", base=env["shas"]["agent/docs"])
    branch(env["bare"], "agent/more-docs", [{"write": "docs/more.md", "content": "m\n"}], "More\n\nTests: passed\n")
    assert run(env) == ["agent/more-docs"]     # no crash; the still-queued branch is skipped
    assert [e.branch for e in mergequeue.list_entries(env["db"], "myapp")] == ["agent/docs", "agent/more-docs"]
