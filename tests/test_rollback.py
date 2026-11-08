import os
import subprocess

import pytest

from agentcommit import mergequeue
from agentcommit.ci import CIResult, FakeCI
from agentcommit.gitwrite import build_commit
from agentcommit.queuerunner import process_batch
from agentcommit.rollback import rollback

ENV_BASE = dict(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")


def git(repo, *args):
    env = dict(os.environ)
    env.update(ENV_BASE, GIT_AUTHOR_NAME="S", GIT_AUTHOR_EMAIL="s@e.x",
               GIT_COMMITTER_NAME="S", GIT_COMMITTER_EMAIL="s@e.x")
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True, encoding="utf-8", env=env).stdout


def has_file(repo, sha, path):
    return subprocess.run(["git", "-C", str(repo), "cat-file", "-e", f"{sha}:{path}"],
                          capture_output=True).returncode == 0


class FileCI:
    """Fails when any of `poison` files exists in the tested commit."""

    def __init__(self, repo, poison, on_run=None):
        self.repo, self.poison, self.on_run = repo, set(poison), on_run
        self.runs = []

    def run(self, repo, sha, *, changes=()):
        self.runs.append(sha)
        if self.on_run:
            self.on_run(len(self.runs))
        bad = [p for p in self.poison if has_file(self.repo, sha, p)]
        return CIResult(not bad, f"FAIL: {bad}" if bad else "PASS", 1.0)


@pytest.fixture
def env(tmp_path):
    w = tmp_path / "work"
    w.mkdir()
    git(w, "init", "-q", "-b", "main")
    (w / "README.md").write_text("hi\n")
    git(w, "add", ".")
    git(w, "commit", "-q", "-m", "seed")
    bare = tmp_path / "repos" / "myapp.git"
    bare.parent.mkdir()
    subprocess.run(["git", "clone", "-q", "--bare", str(w), str(bare)], check=True,
                   env={**os.environ, **ENV_BASE})
    return {"bare": bare, "db": tmp_path / "data" / "server.db"}


def main(env):
    return git(env["bare"], "rev-parse", "refs/heads/main").strip()


def land(env, *names):
    """Queue one branch per name (each adds <name>.txt) and land them in one batch."""
    entries = []
    for n in names:
        sha = build_commit(env["bare"], main(env), [{"write": f"{n}.txt", "content": n}], n, "A", "a@e.x")
        git(env["bare"], "update-ref", f"refs/heads/agent/{n}", sha)
        entries.append(mergequeue.enqueue(env["db"], repo="myapp", branch=f"agent/{n}", sha=sha))
    summary = process_batch(env["bare"], env["db"], "myapp", FakeCI(), batch_size=len(names))
    assert summary["merged"] == [e.id for e in entries]
    return {n: e for n, e in zip(names, entries)}


def human_commit(env, ops):
    sha = build_commit(env["bare"], main(env), ops, "human", "H", "h@e.x")
    git(env["bare"], "update-ref", "refs/heads/main", sha)
    return sha


def run(env, ci, **kw):
    return rollback(env["bare"], env["db"], "myapp", ci, **kw)


def test_main_passes_noop(env):
    land(env, "a", "b")
    before = main(env)
    ci = FileCI(env["bare"], poison=["nothing.txt"])
    assert run(env, ci) == {"status": "ok", "entry": None, "revert_sha": None, "ci_runs": 1}
    assert main(env) == before


def test_reverts_bad_merge(env):
    e = land(env, "a", "b", "c")
    old_tip = main(env)
    ci = FileCI(env["bare"], poison=["b.txt"])
    r = run(env, ci)
    assert r["status"] == "reverted"
    assert r["entry"] == e["b"].id
    assert r["revert_sha"] == main(env)
    assert r["ci_runs"] == len(ci.runs)
    assert git(env["bare"], "log", "-1", "--format=%P", "main").split() == [old_tip]
    assert git(env["bare"], "log", "-1", "--format=%s", "main").strip() == f"Revert queue merge {e['b'].id}"
    assert git(env["bare"], "log", "-1", "--format=%an <%ae>", "main").strip() == "agentcommit <agentcommit@localhost>"
    assert not has_file(env["bare"], "main", "b.txt")
    assert has_file(env["bare"], "main", "a.txt") and has_file(env["bare"], "main", "c.txt")
    got = mergequeue.get(env["db"], e["b"].id)
    assert got.status == "reverted"
    assert "b.txt" in got.log
    assert got.merged_sha == old_tip
    assert mergequeue.get(env["db"], e["a"].id).status == "merged"


def test_reverts_first_merge(env):
    e = land(env, "a", "b", "c", "d")
    r = run(env, FileCI(env["bare"], poison=["a.txt"]))
    assert r["status"] == "reverted" and r["entry"] == e["a"].id
    assert not has_file(env["bare"], "main", "a.txt")


def test_reverts_across_batches(env):
    land(env, "a")
    e = land(env, "b")
    land(env, "c")
    r = run(env, FileCI(env["bare"], poison=["b.txt"]))
    assert r["status"] == "reverted" and r["entry"] == e["b"].id


def test_culprit_outside_window(env):
    land(env, "a", "b", "c")
    before = main(env)
    r = run(env, FileCI(env["bare"], poison=["b.txt"]), window=1)
    assert r["status"] == "not_found" and r["revert_sha"] is None
    assert main(env) == before


def test_broken_before_queue(env):
    human_commit(env, [{"write": "broken.txt", "content": "x"}])
    land(env, "a", "b")
    before = main(env)
    r = run(env, FileCI(env["bare"], poison=["broken.txt"]))
    assert r["status"] == "not_found"
    assert main(env) == before


def test_broken_after_queue_by_human(env):
    land(env, "a", "b")
    human_commit(env, [{"write": "broken.txt", "content": "x"}])
    before = main(env)
    r = run(env, FileCI(env["bare"], poison=["broken.txt"]))
    assert r["status"] == "not_found"
    assert main(env) == before


def test_no_queue_merges(env):
    human_commit(env, [{"write": "broken.txt", "content": "x"}])
    r = run(env, FileCI(env["bare"], poison=["broken.txt"]))
    assert r["status"] == "not_found"


def test_revert_conflict(env):
    e = land(env, "a", "b")
    human_commit(env, [{"write": "b.txt", "content": "human edit"}])
    before = main(env)
    r = run(env, FileCI(env["bare"], poison=["b.txt"]))
    assert r["status"] == "conflict"
    assert r["entry"] == e["b"].id
    assert main(env) == before
    assert mergequeue.get(env["db"], e["b"].id).status == "merged"


def test_main_moved(env):
    e = land(env, "a", "b")
    moved = {}

    def on_run(n):
        if n == 2:   # after the first CI run on the tip, someone pushes to main
            moved["sha"] = human_commit(env, [{"write": "late.txt", "content": "x"}])

    r = run(env, FileCI(env["bare"], poison=["b.txt"], on_run=on_run))
    assert r["status"] == "moved"
    assert main(env) == moved["sha"]
    assert mergequeue.get(env["db"], e["b"].id).status == "merged"


@pytest.mark.parametrize("window", [0, -1, 1.5, True])
def test_bad_window(env, window):
    with pytest.raises(ValueError):
        run(env, FakeCI(), window=window)
