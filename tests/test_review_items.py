import os
import subprocess

import pytest

from agentcommit import mergequeue
from agentcommit.gitwrite import build_commit
from agentcommit.review import ReviewCommit, ReviewFile, ReviewItem, diff, get_item, list_items

ENV_BASE = dict(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")


def git(repo, *args, input=None):
    env = dict(os.environ)
    env.update(ENV_BASE, GIT_AUTHOR_NAME="S", GIT_AUTHOR_EMAIL="s@e.x",
               GIT_COMMITTER_NAME="S", GIT_COMMITTER_EMAIL="s@e.x")
    return subprocess.run(["git", "-C", str(repo), *args], check=True, input=input,
                          capture_output=True, text=True, encoding="utf-8", env=env).stdout


TRAILED = "Fix login\n\nExplain the fix.\n\nSession-Id: s1\nAgent-Model: claude-x\nTests: passed\n"


@pytest.fixture
def env(tmp_path):
    w = tmp_path / "work"
    w.mkdir()
    git(w, "init", "-q", "-b", "main")
    (w / "README.md").write_text("one\ntwo\n")
    git(w, "add", ".")
    git(w, "commit", "-q", "-m", "seed")
    bare = tmp_path / "repos" / "myapp.git"
    bare.parent.mkdir()
    subprocess.run(["git", "clone", "-q", "--bare", str(w), str(bare)], check=True,
                   env={**os.environ, **ENV_BASE})
    main = git(bare, "rev-parse", "main").strip()

    # agent/login: two commits, the first with trailers
    c1 = build_commit(bare, main, [{"write": "src/auth/login.py", "content": "a\nb\nc\n"}], TRAILED, "A", "a@e.x")
    c2 = build_commit(bare, c1, [{"write": "README.md", "content": "one\nTWO\n"}], "Tweak readme", "A", "a@e.x")
    git(bare, "update-ref", "refs/heads/agent/login", c2)
    # agent/merged: already on main
    git(bare, "update-ref", "refs/heads/agent/merged", main)
    # agent/uni: non-ASCII path
    u = build_commit(bare, main, [{"write": "docs/é x.md", "content": "hi\n"}], "Docs", "A", "a@e.x")
    git(bare, "update-ref", "refs/heads/agent/uni", u)
    # feature/human: not an agent branch
    h = build_commit(bare, main, [{"write": "h.txt", "content": "h\n"}], "Human", "H", "h@e.x")
    git(bare, "update-ref", "refs/heads/feature/human", h)
    # agent/bin: binary file, made in a clone and pushed
    w2 = tmp_path / "work2"
    subprocess.run(["git", "clone", "-q", str(bare), str(w2)], check=True, env={**os.environ, **ENV_BASE})
    git(w2, "checkout", "-q", "-b", "agent/bin")
    (w2 / "logo.bin").write_bytes(bytes(range(256)))
    git(w2, "add", ".")
    git(w2, "commit", "-q", "-m", "Add logo")
    git(w2, "push", "-q", "origin", "agent/bin")
    return {"bare": bare, "db": tmp_path / "data" / "server.db", "main": main, "c1": c1, "c2": c2}


def item(env, branch, **kw):
    return get_item(env["bare"], env["db"], "myapp", branch, **kw)


def test_item_basics(env):
    it = item(env, "agent/login")
    assert isinstance(it, ReviewItem)
    assert it.branch == "agent/login"
    assert it.sha == env["c2"]
    assert it.merge_base == env["main"]
    assert it.queue_status is None


def test_commits_oldest_first_with_trailers(env):
    it = item(env, "agent/login")
    assert [c.sha for c in it.commits] == [env["c1"], env["c2"]]
    first, second = it.commits
    assert isinstance(first, ReviewCommit)
    assert first.subject == "Fix login"
    assert "Explain the fix." in first.body
    assert first.session_ids == ["s1"]
    assert first.models == ["claude-x"]
    assert first.tests == ["passed"]
    assert second.subject == "Tweak readme"
    assert second.session_ids == [] and second.models == [] and second.tests == []


def test_files_and_line_counts(env):
    it = item(env, "agent/login")
    assert it.files == [
        ReviewFile("README.md", 1, 1, False),
        ReviewFile("src/auth/login.py", 3, 0, False),
    ]
    assert it.lines_added == 4 and it.lines_removed == 1


def test_binary_file(env):
    it = item(env, "agent/bin")
    assert it.files == [ReviewFile("logo.bin", 0, 0, True)]
    assert it.lines_added == 0


def test_non_ascii_path(env):
    assert [f.path for f in item(env, "agent/uni").files] == ["docs/é x.md"]


def test_none_cases(env):
    assert item(env, "agent/merged") is None
    assert item(env, "agent/nope") is None
    assert item(env, "feature/human") is None
    assert item(env, "main") is None


def test_list_items(env):
    items = list_items(env["bare"], env["db"], "myapp")
    assert [i.branch for i in items] == ["agent/bin", "agent/login", "agent/uni"]


def test_queue_status_newest_entry(env):
    e1 = mergequeue.enqueue(env["db"], repo="myapp", branch="agent/login", sha=env["c2"])
    mergequeue.next_batch(env["db"], "myapp", 1)
    mergequeue.finish(env["db"], e1.id, status="rejected")
    assert item(env, "agent/login").queue_status == "rejected"
    mergequeue.enqueue(env["db"], repo="myapp", branch="agent/login", sha=env["c2"])
    assert item(env, "agent/login").queue_status == "queued"
    mergequeue.enqueue(env["db"], repo="other", branch="agent/uni", sha=env["c2"])
    assert item(env, "agent/uni").queue_status is None


def test_diff(env):
    d = diff(env["bare"], item(env, "agent/login"))
    assert "diff --git a/README.md b/README.md" in d
    assert "-two\n" in d and "+TWO\n" in d
    assert "+++ b/src/auth/login.py" in d


def test_branch_updates_after_main_moves(env):
    moved = build_commit(env["bare"], env["main"], [{"write": "other.txt", "content": "o\n"}], "m", "H", "h@e.x")
    git(env["bare"], "update-ref", "refs/heads/main", moved)
    it = item(env, "agent/login")
    assert it.merge_base == env["main"]
    assert [f.path for f in it.files] == ["README.md", "src/auth/login.py"]


def test_unknown_base(env):
    with pytest.raises(ValueError):
        item(env, "agent/login", base="nope")
    with pytest.raises(ValueError):
        list_items(env["bare"], env["db"], "myapp", base="nope")
