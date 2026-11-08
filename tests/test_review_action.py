import pytest

from agentcommit import cli
from agentcommit.scopes import action_allowed
from agentcommit.tokens import create_token, list_tokens, verify_token


@pytest.fixture
def db(tmp_path):
    return tmp_path / "data" / "server.db"


def make(db, actions):
    return create_token(db, repo="myapp", branches=["agent/*"], paths=[], actions=actions)


def test_review_token(db):
    tok, s = make(db, ["review"])
    assert tok.actions == ["review"]
    assert verify_token(db, s).actions == ["review"]
    assert action_allowed(tok, "review") is True
    assert action_allowed(tok, "read") is False


def test_actions_sorted(db):
    tok, _ = make(db, ["review", "read", "commit"])
    assert tok.actions == ["commit", "read", "review"]


@pytest.mark.parametrize("actions", [["read"], ["commit"], ["read", "commit"]])
def test_other_tokens_cannot_review(db, actions):
    tok, _ = make(db, actions)
    assert action_allowed(tok, "review") is False


def test_still_rejects_unknown(db):
    with pytest.raises(ValueError):
        make(db, ["merge"])


def test_cli_create_and_list(db, capsys):
    code = cli.main(["token", "create", "--db", str(db), "--repo", "myapp", "--action", "review", "--action", "read"])
    out, _ = capsys.readouterr()
    assert code == 0
    assert verify_token(db, out.strip()).actions == ["read", "review"]
    cli.main(["token", "list", "--db", str(db)])
    out, _ = capsys.readouterr()
    assert "actions=read,review" in out
    assert [t.actions for t in list_tokens(db)] == [["read", "review"]]
