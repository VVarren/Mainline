import os
import subprocess

import pytest

from agentcommit import mergequeue
from agentcommit.ci import CIResult, FakeCI
from agentcommit.gitwrite import build_commit
from agentcommit.queuerunner import process_batch

ENV_BASE = dict(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
SID = "session-a"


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
    (w / "shared.txt").write_text("base\n")
    git(w, "add", ".")
    git(w, "commit", "-q", "-m", "seed")
    bare = tmp_path / "repos" / "myapp.git"
    bare.parent.mkdir()
    subprocess.run(["git", "clone", "-q", "--bare", str(w), str(bare)], check=True,
                   env={**os.environ, **ENV_BASE})
    return {"bare": bare, "db": tmp_path / "data" / "server.db"}


def main(env):
    return git(env["bare"], "rev-parse", "refs/heads/main").strip()


def queue(env, name, ops, session_id=SID):
    sha = build_commit(env["bare"], main(env), ops, f"change {name}", "A", "a@e.x")
    git(env["bare"], "update-ref", f"refs/heads/agent/{name}", sha)
    return mergequeue.enqueue(env["db"], repo="myapp", branch=f"agent/{name}", sha=sha, session_id=session_id)


def files(env, rev):
    return sorted(git(env["bare"], "ls-tree", "-r", "--name-only", rev).split())


def status(env, e):
    return mergequeue.get(env["db"], e.id)


def run(env, ci, **kw):
    return process_batch(env["bare"], env["db"], "myapp", ci, **kw)


def test_empty_queue(env):
    before = main(env)
    assert run(env, FakeCI()) == {"processed": 0, "merged": [], "rejected": [], "flaky": [],
                                  "requeued": [], "main": None, "ci_runs": 0}
    assert main(env) == before


def test_all_good(env):
    a = queue(env, "a", [{"write": "a.txt", "content": "a"}])
    b = queue(env, "b", [{"write": "b.txt", "content": "b"}])
    ci = FakeCI()
    s = run(env, ci)
    assert s["processed"] == 2 and s["merged"] == [a.id, b.id] and s["rejected"] == []
    assert s["ci_runs"] == 1
    assert s["main"] == main(env)
    assert files(env, "main") == ["a.txt", "b.txt", "shared.txt"]
    for e in (a, b):
        got = status(env, e)
        assert got.status == "merged" and got.merged_sha == s["main"] and got.flaky is False
        assert got.session_id == SID
    # the commit that landed is exactly the commit CI passed
    assert ci.runs[-1]["sha"] == s["main"]
    assert ci.runs[-1]["changes"] == (a.id, b.id)


def test_one_bad(env):
    a = queue(env, "a", [{"write": "a.txt", "content": "a"}])
    b = queue(env, "b", [{"write": "b.txt", "content": "b"}])
    c = queue(env, "c", [{"write": "c.txt", "content": "c"}])
    ci = FakeCI(fails=lambda changes: b.id in changes)
    s = run(env, ci)
    assert s["merged"] == [a.id, c.id]
    assert s["rejected"] == [b.id]
    assert files(env, "main") == ["a.txt", "c.txt", "shared.txt"]
    assert status(env, b).status == "rejected" and status(env, b).log == "FAIL"
    assert status(env, b).session_id == SID
    assert status(env, a).merged_sha == main(env)
    passing = [r for r in ci.runs if r["sha"] == main(env)]
    assert passing and passing[-1]["changes"] == (a.id, c.id)
    assert s["ci_runs"] == len(ci.runs)


def test_all_bad_main_unchanged(env):
    before = main(env)
    a = queue(env, "a", [{"write": "a.txt", "content": "a"}])
    b = queue(env, "b", [{"write": "b.txt", "content": "b"}])
    s = run(env, FakeCI(fails=lambda changes: bool(changes)))
    assert s["rejected"] == [a.id, b.id] and s["merged"] == [] and s["main"] is None
    assert main(env) == before


def test_textual_conflict_rejected_without_ci(env):
    a = queue(env, "a", [{"write": "shared.txt", "content": "A\n"}])
    b = queue(env, "b", [{"write": "shared.txt", "content": "B\n"}])
    ci = FakeCI()
    s = run(env, ci)
    assert s["merged"] == [a.id] and s["rejected"] == [b.id]
    assert status(env, b).log == "merge conflict: shared.txt"
    assert all(b.id not in r["changes"] for r in ci.runs)
    assert git(env["bare"], "show", "main:shared.txt") == "A\n"


class ScriptedCI:
    """Fails on the run numbers in `fail_runs` (1-based), passes otherwise."""

    def __init__(self, fail_runs, on_run=None):
        self.fail_runs = set(fail_runs)
        self.on_run = on_run
        self.runs = []

    def run(self, repo, sha, *, changes=()):
        self.runs.append({"repo": repo, "sha": sha, "changes": tuple(changes)})
        if self.on_run:
            self.on_run(len(self.runs))
        n = len(self.runs)
        return CIResult(n not in self.fail_runs, f"run {n}", 1.0)


def test_flaky(env):
    a = queue(env, "a", [{"write": "a.txt", "content": "a"}])
    b = queue(env, "b", [{"write": "b.txt", "content": "b"}])
    c = queue(env, "c", [{"write": "c.txt", "content": "c"}])
    # runs: 1 abc F, 2 ab F, 3 a P, 4 ab F, 5 ab (retry b) P, 6 abc P
    ci = ScriptedCI(fail_runs={1, 2, 4})
    s = run(env, ci)
    assert s["merged"] == [a.id, b.id, c.id]
    assert s["flaky"] == [b.id]
    assert s["ci_runs"] == 6
    assert status(env, b).flaky is True and status(env, a).flaky is False
    # same subset -> same commit: run 1 and run 6 tested the same sha, and run 6's sha landed
    assert ci.runs[0]["sha"] == ci.runs[5]["sha"] == main(env)


def test_main_moved_during_processing(env):
    a = queue(env, "a", [{"write": "a.txt", "content": "a"}])
    moved = {}

    def move_main(n):
        if n == 1:
            sha = build_commit(env["bare"], main(env), [{"write": "human.txt", "content": "h"}], "human", "H", "h@e.x")
            git(env["bare"], "update-ref", "refs/heads/main", sha)
            moved["sha"] = sha

    s = run(env, ScriptedCI(fail_runs=set(), on_run=move_main))
    assert s["requeued"] == [a.id] and s["merged"] == [] and s["main"] is None
    assert main(env) == moved["sha"]
    assert status(env, a).status == "queued"


def test_exception_requeues(env):
    a = queue(env, "a", [{"write": "a.txt", "content": "a"}])
    b = queue(env, "b", [{"write": "b.txt", "content": "b"}])

    class Boom:
        def run(self, *a, **k):
            raise RuntimeError("CI exploded")

    with pytest.raises(RuntimeError):
        run(env, Boom())
    assert status(env, a).status == "queued" and status(env, b).status == "queued"


def test_batch_size(env):
    a = queue(env, "a", [{"write": "a.txt", "content": "a"}])
    b = queue(env, "b", [{"write": "b.txt", "content": "b"}])
    s = run(env, FakeCI(), batch_size=1)
    assert s["processed"] == 1 and s["merged"] == [a.id]
    assert status(env, b).status == "queued"
    s2 = run(env, FakeCI(), batch_size=1)
    assert s2["merged"] == [b.id]
    assert files(env, "main") == ["a.txt", "b.txt", "shared.txt"]


def test_queue_merges_on_first_parent_history(env):
    a = queue(env, "a", [{"write": "a.txt", "content": "a"}])
    b = queue(env, "b", [{"write": "b.txt", "content": "b"}])
    run(env, FakeCI())
    subjects = git(env["bare"], "log", "--first-parent", "--format=%s", "main").splitlines()
    assert subjects[:2] == [f"Merge queue: {b.id}", f"Merge queue: {a.id}"]
