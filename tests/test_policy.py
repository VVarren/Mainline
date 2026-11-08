import sqlite3

import pytest

from agentcommit.policy import Policy, approvals, approve, auto_approvable, matches, required_approvals

S1 = "1" * 40
S2 = "2" * 40


@pytest.mark.parametrize("path,pattern,ok", [
    ("README.md", "*.md", True),
    ("a/b.md", "*.md", True),
    ("a/md", "*.md", False),
    ("a/b.mdx", "*.md", False),
    ("docs/guide.html", "docs/", True),
    ("src/docs/x.py", "docs/", True),
    ("mydocs/x", "docs/", False),
    ("billing/pay.py", "billing/", True),
    ("src/billing/x.py", "billing/", True),
    ("billing2/x.py", "billing/", False),
    ("Makefile", "Makefile", True),
    ("sub/Makefile", "Makefile", True),
    ("Makefile.bak", "Makefile", False),
])
def test_matches(path, pattern, ok):
    assert matches(path, pattern) is ok


# --- required approvals ---

def test_required_default():
    assert required_approvals(["src/app.py"]) == 1


def test_required_billing():
    assert required_approvals(["src/app.py", "src/billing/pay.py"]) == 2


def test_required_custom_policy():
    p = Policy(two_approval_patterns=("payments/",), default_approvals=3)
    assert required_approvals(["src/app.py"], p) == 3
    assert required_approvals(["payments/x.py"], p) == 3
    p2 = Policy(two_approval_patterns=("payments/",), default_approvals=1)
    assert required_approvals(["payments/x.py"], p2) == 2


# --- auto approval ---

def test_auto_docs_with_passing_tests():
    assert auto_approvable(["README.md", "docs/guide.html"], ["passed"]) is True


@pytest.mark.parametrize("paths,trailers", [
    (["README.md", "src/app.py"], ["passed"]),     # not docs-only
    (["README.md"], []),                           # no Tests trailer
    (["README.md"], ["not_run"]),                  # not passed
    (["README.md"], ["passed", "failed"]),         # a failure
    ([], ["passed"]),                              # nothing changed
    (["billing/README.md"], ["passed"]),           # two-approval path
])
def test_not_auto(paths, trailers):
    assert auto_approvable(paths, trailers) is False


def test_auto_custom_docs_patterns():
    p = Policy(docs_patterns=("*.rst",))
    assert auto_approvable(["guide.rst"], ["passed"], p) is True
    assert auto_approvable(["README.md"], ["passed"], p) is False


# --- approvals ---

@pytest.fixture
def db(tmp_path):
    return tmp_path / "data" / "server.db"


def add(db, reviewer, sha=S1, branch="agent/a", repo="myapp"):
    return approve(db, repo=repo, branch=branch, sha=sha, reviewer=reviewer)


def test_approve_and_list(db):
    assert add(db, "alice") is True
    assert add(db, "bob") is True
    assert approvals(db, "myapp", "agent/a", S1) == ["alice", "bob"]


def test_duplicate(db):
    assert add(db, "alice") is True
    assert add(db, "alice") is False
    assert approvals(db, "myapp", "agent/a", S1) == ["alice"]


def test_bound_to_sha(db):
    add(db, "alice", sha=S1)
    assert approvals(db, "myapp", "agent/a", S2) == []
    assert add(db, "alice", sha=S2) is True
    assert approvals(db, "myapp", "agent/a", S2) == ["alice"]


def test_scoped_by_repo_and_branch(db):
    add(db, "alice")
    assert approvals(db, "other", "agent/a", S1) == []
    assert approvals(db, "myapp", "agent/b", S1) == []


def test_reviewer_with_spaces_and_policy_name(db):
    assert add(db, "Alice Smith") is True
    assert add(db, "policy:auto") is True


def test_missing_db(db):
    assert approvals(db, "myapp", "agent/a", S1) == []
    assert not db.exists()


def test_db_without_table(db):
    db.parent.mkdir(parents=True)
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE tokens (id TEXT)")
    conn.commit()
    conn.close()
    assert approvals(db, "myapp", "agent/a", S1) == []


@pytest.mark.parametrize("kw", [
    dict(repo="../x"), dict(branch="-x"), dict(branch="a..b"), dict(branch=""),
    dict(sha="abc"), dict(sha="A" * 40),
    dict(reviewer=""), dict(reviewer="x" * 201), dict(reviewer="a\nb"), dict(reviewer=5),
])
def test_invalid(db, kw):
    args = dict(repo="myapp", branch="agent/a", sha=S1, reviewer="alice")
    args.update(kw)
    with pytest.raises(ValueError):
        approve(db, **args)


def test_parameterized(db):
    evil = "x'); DROP TABLE approvals; --"
    assert add(db, evil) is True
    assert approvals(db, "myapp", "agent/a", S1) == [evil]
