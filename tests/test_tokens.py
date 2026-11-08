import dataclasses
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from agentcommit.tokens import Token, TokenError, create_token, list_tokens, revoke_token, verify_token

T0 = datetime(2026, 11, 7, 12, 0, 0, tzinfo=timezone.utc)
SID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture
def db(tmp_path):
    return tmp_path / "data" / "server.db"


def make(db, **kw):
    args = dict(repo="myapp", branches=["agent/*"], paths=[], actions=["commit", "read"], now=T0)
    args.update(kw)
    return create_token(db, **args)


def reason(db, s, now=T0):
    with pytest.raises(TokenError) as exc:
        verify_token(db, s, now=now)
    return exc.value.reason


# --- create ---

def test_create_returns_token_and_string(db):
    tok, s = make(db, session_id=SID, label="ci bot", paths=["src/billing/"])
    assert isinstance(tok, Token)
    assert s.startswith(f"ac_{tok.id}_")
    assert len(tok.id) == 16 and all(c in "0123456789abcdef" for c in tok.id)
    assert tok.repo == "myapp"
    assert tok.branches == ["agent/*"]
    assert tok.paths == ["src/billing"]
    assert tok.actions == ["commit", "read"]
    assert tok.session_id == SID
    assert tok.label == "ci bot"
    assert tok.created_at == T0
    assert tok.expires_at == T0 + timedelta(seconds=3600)
    assert tok.revoked_at is None


def test_actions_sorted_and_deduped(db):
    tok, _ = make(db, actions=["read", "commit", "read"])
    assert tok.actions == ["commit", "read"]


def test_custom_ttl(db):
    tok, _ = make(db, ttl_seconds=60)
    assert tok.expires_at == T0 + timedelta(seconds=60)


def test_tokens_are_unique(db):
    _, a = make(db)
    _, b = make(db)
    assert a != b


def test_secret_not_stored_in_plaintext(db):
    _, s = make(db)
    secret = s.split("_", 2)[2]
    raw = db.read_bytes()
    assert secret.encode() not in raw


# --- verify ---

def test_verify_ok(db):
    tok, s = make(db)
    got = verify_token(db, s, now=T0 + timedelta(minutes=5))
    assert got == tok


def test_verify_default_now(db):
    _, s = create_token(db, repo="myapp", branches=["agent/*"], paths=[], actions=["read"])
    assert verify_token(db, s).repo == "myapp"


def test_expired(db):
    _, s = make(db, ttl_seconds=60)
    assert verify_token(db, s, now=T0 + timedelta(seconds=59))
    assert reason(db, s, now=T0 + timedelta(seconds=60)) == "expired"


def test_wrong_secret_is_unknown(db):
    tok, s = make(db)
    assert reason(db, f"ac_{tok.id}_wrongsecret") == "unknown"


def test_unknown_id(db):
    make(db)
    assert reason(db, "ac_0123456789abcdef_whatever") == "unknown"


def test_missing_db_is_unknown_and_not_created(db):
    assert reason(db, "ac_0123456789abcdef_whatever") == "unknown"
    assert not db.exists()


@pytest.mark.parametrize("s", [
    "", "ac_", "ac_abc_secret", "xx_0123456789abcdef_secret", "ac_0123456789abcdef_",
    "ac_0123456789ABCDEF_secret", "ac_0123456789abcdeg_secret", "Bearer ac_x", None, 5,
])
def test_malformed(db, s):
    make(db)
    assert reason(db, s) == "malformed"


def test_secret_with_underscores(db, monkeypatch):
    import secrets
    monkeypatch.setattr(secrets, "token_urlsafe", lambda n=None: "a_b-c_d")
    tok, s = make(db)
    assert s == f"ac_{tok.id}_a_b-c_d"
    assert verify_token(db, s, now=T0) == tok


# --- revoke ---

def test_revoke(db):
    tok, s = make(db)
    assert revoke_token(db, tok.id, now=T0 + timedelta(minutes=1)) is True
    assert reason(db, s) == "revoked"
    assert revoke_token(db, tok.id) is False


def test_revoked_checked_before_expired(db):
    tok, s = make(db, ttl_seconds=60)
    revoke_token(db, tok.id, now=T0)
    assert reason(db, s, now=T0 + timedelta(hours=1)) == "revoked"


def test_revoke_unknown(db):
    make(db)
    assert revoke_token(db, "0123456789abcdef") is False


def test_revoke_one_keeps_others(db):
    a, sa = make(db)
    b, sb = make(db)
    revoke_token(db, a.id)
    assert verify_token(db, sb, now=T0) == b


# --- list ---

def test_list(db):
    a, _ = make(db, now=T0)
    b, _ = make(db, now=T0 + timedelta(seconds=1))
    revoke_token(db, a.id, now=T0 + timedelta(seconds=2))
    toks = list_tokens(db)
    assert [t.id for t in toks] == [a.id, b.id]
    assert toks[0].revoked_at == T0 + timedelta(seconds=2)
    assert toks[1].revoked_at is None


def test_list_has_no_secret_fields(db):
    _, s = make(db)
    secret = s.split("_", 2)[2]
    for t in list_tokens(db):
        for f in dataclasses.fields(t):
            v = getattr(t, f.name)
            assert secret not in str(v)
        assert not any("hash" in f.name or "secret" in f.name for f in dataclasses.fields(t))


def test_list_missing_db(db):
    assert list_tokens(db) == []
    assert not db.exists()


# --- validation ---

@pytest.mark.parametrize("kw", [
    dict(repo=""),
    dict(repo="../x"),
    dict(repo=".hidden"),
    dict(repo="a/b"),
    dict(branches=[]),
    dict(branches=[""]),
    dict(branches=["agent/ x"]),
    dict(branches=["a*b"]),
    dict(branches=["**"]),
    dict(branches="agent/*"),
    dict(paths=["../x"]),
    dict(paths=["/abs"]),
    dict(paths=[".git"]),
    dict(paths=[""]),
    dict(paths="src"),
    dict(actions=[]),
    dict(actions=["merge"]),
    dict(actions="read"),
    dict(session_id="has space"),
    dict(session_id=""),
    dict(label="x" * 201),
    dict(label=5),
    dict(ttl_seconds=0),
    dict(ttl_seconds=-5),
    dict(ttl_seconds=1.5),
    dict(ttl_seconds=True),
])
def test_invalid_inputs(db, kw):
    with pytest.raises(ValueError):
        make(db, **kw)


@pytest.mark.parametrize("branches", [["*"], ["agent/*"], ["agent-*"], ["main", "agent/x"]])
def test_valid_branch_patterns(db, branches):
    tok, _ = make(db, branches=branches)
    assert tok.branches == branches


def test_star_repo(db):
    tok, _ = make(db, repo="*")
    assert tok.repo == "*"


def test_parameterized_sql_survives_quotes(db):
    tok, s = make(db, label="it's \"quoted\"; DROP TABLE tokens; --")
    assert verify_token(db, s, now=T0).label == "it's \"quoted\"; DROP TABLE tokens; --"
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT count(*) FROM tokens").fetchone()[0] == 1
    conn.close()
