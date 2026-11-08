from types import SimpleNamespace

import pytest

from agentcommit.scopes import action_allowed, branch_allowed, has_full_path_access, path_allowed, repo_allowed


def tok(repo="myapp", branches=("agent/*",), paths=(), actions=("read", "commit")):
    return SimpleNamespace(repo=repo, branches=list(branches), paths=list(paths), actions=list(actions))


@pytest.mark.parametrize("token_repo,repo,ok", [
    ("myapp", "myapp", True),
    ("myapp", "other", False),
    ("myapp", "myapp2", False),
    ("*", "anything", True),
    ("*", "myapp", True),
])
def test_repo_allowed(token_repo, repo, ok):
    assert repo_allowed(tok(repo=token_repo), repo) is ok


@pytest.mark.parametrize("actions,action,ok", [
    (["read"], "read", True),
    (["read"], "commit", False),
    (["commit"], "read", False),
    (["commit", "read"], "commit", True),
    (["read"], "merge", False),
])
def test_action_allowed(actions, action, ok):
    assert action_allowed(tok(actions=actions), action) is ok


@pytest.mark.parametrize("patterns,branch,ok", [
    (["agent/*"], "agent/x", True),
    (["agent/*"], "agent/x/y", True),
    (["agent/*"], "agent/", False),
    (["agent/*"], "agent", False),
    (["agent/*"], "agents/x", False),
    (["agent/*"], "main", False),
    (["agent/*"], "", False),
    (["*"], "main", True),
    (["*"], "agent/x", True),
    (["*"], "", False),
    (["agent-*"], "agent-1", True),
    (["agent-*"], "agent-", False),
    (["agent/fix"], "agent/fix", True),
    (["agent/fix"], "agent/fix2", False),
    (["agent/fix"], "agent/fix/x", False),
    (["agent/a/*", "agent/b"], "agent/b", True),
    (["agent/a/*", "agent/b"], "agent/a/1", True),
    (["agent/a/*", "agent/b"], "agent/c", False),
    ([], "agent/x", False),
])
def test_branch_allowed(patterns, branch, ok):
    assert branch_allowed(tok(branches=patterns), branch) is ok


@pytest.mark.parametrize("prefixes,path,ok", [
    ([], "anything/at/all.py", True),
    ([], "", True),
    (["src/billing"], "src/billing/a.py", True),
    (["src/billing/"], "src/billing/a.py", True),
    (["src/billing"], "src/billing", True),
    (["src/billing/"], "src/billing", True),
    (["src/billing"], "src/billing/deep/x.py", True),
    (["src/billing"], "src/billing2/a.py", False),
    (["src/billing"], "src/billing.py", False),
    (["src/billing"], "src", False),
    (["src/billing"], "src/other.py", False),
    (["src/billing"], "", False),
    (["src/billing", "docs"], "docs/readme.md", True),
    (["src/billing", "docs"], "docsx/readme.md", False),
    (["README.md"], "README.md", True),
    (["README.md"], "README.md.bak", False),
])
def test_path_allowed(prefixes, path, ok):
    assert path_allowed(tok(paths=prefixes), path) is ok


def test_has_full_path_access():
    assert has_full_path_access(tok(paths=[])) is True
    assert has_full_path_access(tok(paths=["src"])) is False


def test_does_not_import_token_store():
    import agentcommit.scopes as scopes
    src = open(scopes.__file__).read()
    assert "import tokens" not in src
    assert "from .tokens" not in src
    assert "agentcommit.tokens" not in src
