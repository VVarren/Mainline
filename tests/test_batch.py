import os
import subprocess

import pytest

from agentcommit.batch import BatchResult, build_candidate
from agentcommit.gitwrite import build_commit

ENV_BASE = dict(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")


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
    (w / "README.md").write_text("line1\n")
    (w / "shared.txt").write_text("base\n")
    git(w, "add", ".")
    git(w, "commit", "-q", "-m", "seed")
    bare = tmp_path / "repo.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(w), str(bare)], check=True,
                   env={**os.environ, **ENV_BASE})
    return bare


def branch_from(repo, base, ops):
    return build_commit(repo, base, ops, "agent change", "A", "a@e.x")


def main(repo):
    return git(repo, "rev-parse", "main").strip()


def show(repo, rev, path):
    return git(repo, "show", f"{rev}:{path}")


def parents(repo, sha):
    return git(repo, "log", "-1", "--format=%P", sha).split()


def test_clean_batch(repo):
    base = main(repo)
    a = branch_from(repo, base, [{"write": "a.txt", "content": "a\n"}])
    b = branch_from(repo, base, [{"write": "b.txt", "content": "b\n"}])
    r = build_candidate(repo, base, [("A", a), ("B", b)])
    assert isinstance(r, BatchResult)
    assert r.included == ["A", "B"]
    assert r.conflicts == {}
    assert show(repo, r.sha, "a.txt") == "a\n"
    assert show(repo, r.sha, "b.txt") == "b\n"
    # first-parent chain: candidate -> merge A -> base
    merge_b = r.sha
    merge_a = parents(repo, merge_b)[0]
    assert parents(repo, merge_b) == [merge_a, b]
    assert parents(repo, merge_a) == [base, a]
    assert git(repo, "log", "-1", "--format=%s", merge_a).strip() == "Merge queue: A"
    assert git(repo, "log", "-1", "--format=%an <%ae>|%cn <%ce>", merge_b).strip() == \
        "agentcommit <agentcommit@localhost>|agentcommit <agentcommit@localhost>"


def test_always_merge_commit_even_if_fast_forward(repo):
    base = main(repo)
    a = branch_from(repo, base, [{"write": "a.txt", "content": "a\n"}])
    r = build_candidate(repo, base, [("A", a)])
    assert r.sha != a
    assert parents(repo, r.sha) == [base, a]


def test_conflicting_middle_item_skipped(repo):
    base = main(repo)
    a = branch_from(repo, base, [{"write": "shared.txt", "content": "A\n"}])
    b = branch_from(repo, base, [{"write": "shared.txt", "content": "B\n"}])
    c = branch_from(repo, base, [{"write": "c.txt", "content": "c\n"}])
    r = build_candidate(repo, base, [("A", a), ("B", b), ("C", c)])
    assert r.included == ["A", "C"]
    assert r.conflicts == {"B": ["shared.txt"]}
    assert show(repo, r.sha, "shared.txt") == "A\n"
    assert show(repo, r.sha, "c.txt") == "c\n"
    # C merged on top of A's merge, B left no trace
    assert parents(repo, r.sha)[1] == c
    assert parents(repo, parents(repo, r.sha)[0])[1] == a


def test_non_ascii_conflict_path(repo):
    base = main(repo)
    seed = branch_from(repo, base, [{"write": "é x.txt", "content": "0\n"}])
    a = branch_from(repo, seed, [{"write": "é x.txt", "content": "A\n"}])
    b = branch_from(repo, seed, [{"write": "é x.txt", "content": "B\n"}])
    r = build_candidate(repo, seed, [("A", a), ("B", b)])
    assert r.conflicts == {"B": ["é x.txt"]}


def test_already_contained_item(repo):
    base = main(repo)
    a = branch_from(repo, base, [{"write": "a.txt", "content": "a\n"}])
    git(repo, "update-ref", "refs/heads/main", a)
    r = build_candidate(repo, a, [("A", a)])
    assert r.sha == a
    assert r.included == ["A"]


def test_same_item_twice_second_is_noop(repo):
    base = main(repo)
    a = branch_from(repo, base, [{"write": "a.txt", "content": "a\n"}])
    r = build_candidate(repo, base, [("A", a), ("A2", a)])
    assert r.included == ["A", "A2"]
    assert parents(repo, r.sha) == [base, a]


def test_empty_items(repo):
    base = main(repo)
    r = build_candidate(repo, "main", [])
    assert r == BatchResult(base, [], {})


def test_base_can_be_branch_name(repo):
    base = main(repo)
    a = branch_from(repo, base, [{"write": "a.txt", "content": "a\n"}])
    assert parents(repo, build_candidate(repo, "main", [("A", a)]).sha)[0] == base


def test_no_refs_move(repo):
    base = main(repo)
    before = git(repo, "for-each-ref")
    a = branch_from(repo, base, [{"write": "a.txt", "content": "a\n"}])
    build_candidate(repo, base, [("A", a)])
    assert git(repo, "for-each-ref") == before


@pytest.mark.parametrize("bad", ["0" * 40, "nope", "--all"])
def test_unknown_sha(repo, bad):
    base = main(repo)
    a = branch_from(repo, base, [{"write": "a.txt", "content": "a\n"}])
    with pytest.raises(ValueError):
        build_candidate(repo, base, [("A", a), ("X", bad)])


def test_unknown_base(repo):
    with pytest.raises(ValueError):
        build_candidate(repo, "nope", [])
