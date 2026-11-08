import os
import subprocess
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from agentcommit import cli
from agentcommit.audit import record
from agentcommit.tokens import list_tokens, verify_token

SID = "11111111-2222-3333-4444-555555555555"
ENV_BASE = dict(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")


@pytest.fixture
def db(tmp_path):
    return tmp_path / "data" / "server.db"


def run(capsys, *argv):
    code = cli.main(list(argv))
    out, err = capsys.readouterr()
    return code, out, err


def create(capsys, db, *extra):
    return run(capsys, "token", "create", "--db", str(db), "--repo", "myapp", "--action", "read", *extra)


# --- token create ---

def test_create_prints_only_token(capsys, db):
    code, out, err = create(capsys, db)
    assert code == 0
    s = out.strip()
    assert out == s + "\n"
    assert s.startswith("ac_")
    tok = verify_token(db, s)
    assert tok.id in err
    assert tok.expires_at.isoformat()[:16] in err
    assert s not in err


def test_create_defaults(capsys, db):
    before = datetime.now(timezone.utc)
    _, out, _ = create(capsys, db)
    tok = verify_token(db, out.strip())
    assert tok.branches == ["agent/*"]
    assert tok.paths == []
    assert tok.actions == ["read"]
    assert tok.session_id is None
    assert timedelta(minutes=59) < tok.expires_at - before < timedelta(minutes=61)


def test_create_all_options(capsys, db):
    code, out, _ = run(capsys, "token", "create", "--db", str(db), "--repo", "*",
                       "--action", "read", "--action", "commit",
                       "--branch", "agent/billing/*", "--branch", "agent/x",
                       "--path", "src/billing/", "--path", "docs",
                       "--session", SID, "--label", "billing bot", "--ttl", "30m")
    assert code == 0
    tok = verify_token(db, out.strip())
    assert tok.repo == "*"
    assert tok.actions == ["commit", "read"]
    assert tok.branches == ["agent/billing/*", "agent/x"]
    assert tok.paths == ["src/billing", "docs"]
    assert tok.session_id == SID
    assert tok.label == "billing bot"
    assert tok.expires_at - tok.created_at == timedelta(minutes=30)


@pytest.mark.parametrize("ttl,seconds", [
    ("3600", 3600), ("45s", 45), ("30m", 1800), ("2h", 7200), ("1d", 86400),
])
def test_ttl_formats(capsys, db, ttl, seconds):
    _, out, _ = create(capsys, db, "--ttl", ttl)
    tok = verify_token(db, out.strip())
    assert tok.expires_at - tok.created_at == timedelta(seconds=seconds)


@pytest.mark.parametrize("ttl", ["0", "-5", "0m", "1w", "abc", "1.5h", "", "h"])
def test_bad_ttl(capsys, db, ttl):
    code, out, err = create(capsys, db, "--ttl", ttl)
    assert code == 1
    assert out == ""
    assert err.startswith("agentcommit: ")


@pytest.mark.parametrize("extra", [
    ["--repo", "../x"],
    ["--action", "merge"],
    ["--branch", "a*b"],
    ["--path", "../etc"],
    ["--session", "has space"],
])
def test_create_bad_values(capsys, db, extra):
    args = ["token", "create", "--db", str(db), "--repo", "myapp", "--action", "read"]
    # later flags override/add to earlier ones
    code, out, err = run(capsys, *(args + extra))
    assert code == 1
    assert out == ""
    assert err.startswith("agentcommit: ")


def test_create_needs_action(capsys, db):
    with pytest.raises(SystemExit) as exc:
        cli.main(["token", "create", "--db", str(db), "--repo", "myapp"])
    assert exc.value.code != 0


# --- token list ---

def test_list(capsys, db):
    _, a, _ = create(capsys, db, "--path", "src")
    _, b, _ = create(capsys, db, "--session", SID)
    ta, tb = (verify_token(db, x.strip()) for x in (a, b))
    run(capsys, "token", "revoke", "--db", str(db), ta.id)
    code, out, _ = run(capsys, "token", "list", "--db", str(db))
    assert code == 0
    lines = out.strip().splitlines()
    assert len(lines) == 2
    assert lines[0].startswith(ta.id)
    assert "repo=myapp" in lines[0] and "actions=read" in lines[0]
    assert "branches=agent/*" in lines[0] and "paths=src" in lines[0]
    assert "session=-" in lines[0] and "expires=" in lines[0]
    assert lines[0].rstrip().endswith("revoked")
    assert lines[1].startswith(tb.id)
    assert "paths=*" in lines[1] and f"session={SID}" in lines[1]
    assert "revoked" not in lines[1]
    for s in (a.strip(), b.strip()):
        assert s.split("_", 2)[2] not in out


def test_list_missing_db(capsys, db):
    assert run(capsys, "token", "list", "--db", str(db)) == (0, "", "")
    assert not db.exists()


# --- token revoke ---

def test_revoke(capsys, db):
    _, s, _ = create(capsys, db)
    tok = verify_token(db, s.strip())
    code, out, _ = run(capsys, "token", "revoke", "--db", str(db), tok.id)
    assert code == 0
    assert out.strip() == f"revoked {tok.id}"
    assert list_tokens(db)[0].revoked_at is not None
    code, out, err = run(capsys, "token", "revoke", "--db", str(db), tok.id)
    assert code == 1
    assert err.startswith("agentcommit: ")


def test_revoke_unknown(capsys, db):
    create(capsys, db)
    code, _, err = run(capsys, "token", "revoke", "--db", str(db), "0123456789abcdef")
    assert code == 1
    assert err.startswith("agentcommit: ")


# --- audit ---

def test_audit(capsys, db):
    record(db, method="GET", path="/repos/a/tree", status=200, repo="a", token_id="t1")
    record(db, method="POST", path="/repos/b/changes", status=403, repo="b", token_id="t2", session_id=SID)
    code, out, _ = run(capsys, "audit", "--db", str(db))
    assert code == 0
    lines = out.strip().splitlines()
    assert len(lines) == 2
    assert "POST" in lines[0] and "/repos/b/changes" in lines[0] and "403" in lines[0]
    assert "repo=b" in lines[0] and "token=t2" in lines[0] and f"session={SID}" in lines[0]
    assert "GET" in lines[1] and "session=-" in lines[1]


def test_audit_filters_and_limit(capsys, db):
    for i in range(5):
        record(db, method="GET", path=f"/p{i}", status=200, repo="a" if i % 2 else "b", token_id=f"t{i}")
    _, out, _ = run(capsys, "audit", "--db", str(db), "--limit", "2")
    lines = out.strip().splitlines()
    assert len(lines) == 2
    assert "/p4" in lines[0] and "/p3" in lines[1]
    _, out, _ = run(capsys, "audit", "--db", str(db), "--repo", "a")
    assert len(out.strip().splitlines()) == 2
    _, out, _ = run(capsys, "audit", "--db", str(db), "--token", "t0")
    lines = out.strip().splitlines()
    assert len(lines) == 1 and "/p0" in lines[0]


def test_audit_bad_limit(capsys, db):
    code, _, err = run(capsys, "audit", "--db", str(db), "--limit", "0")
    assert code == 1
    assert err.startswith("agentcommit: ")


def test_audit_missing_db(capsys, db):
    assert run(capsys, "audit", "--db", str(db)) == (0, "", "")
    assert not db.exists()


# --- serve ---

@pytest.fixture
def repos(tmp_path):
    w = tmp_path / "work"
    w.mkdir()
    env = {**os.environ, **ENV_BASE, "GIT_AUTHOR_NAME": "S", "GIT_AUTHOR_EMAIL": "s@e.x",
           "GIT_COMMITTER_NAME": "S", "GIT_COMMITTER_EMAIL": "s@e.x"}
    subprocess.run(["git", "-C", str(w), "init", "-q", "-b", "main"], check=True, env=env)
    (w / "README.md").write_text("hi\n")
    subprocess.run(["git", "-C", str(w), "add", "."], check=True, env=env)
    subprocess.run(["git", "-C", str(w), "commit", "-q", "-m", "seed"], check=True, env=env)
    root = tmp_path / "repos"
    root.mkdir()
    subprocess.run(["git", "clone", "-q", "--bare", str(w), str(root / "myapp.git")], check=True, env=env)
    return root


def serve_app(monkeypatch, repos, db, *extra):
    import uvicorn
    apps = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: apps.append(app))
    assert cli.main(["serve", "--repos-root", str(repos), "--db", str(db), *extra]) == 0
    return TestClient(apps[0])


def test_serve_auth_and_audit_on_by_default(monkeypatch, repos, db):
    client = serve_app(monkeypatch, repos, db)
    assert client.get("/repos/myapp/tree").status_code == 401
    from agentcommit.audit import recent
    assert recent(db)[0]["status"] == 401


def test_serve_token_works(monkeypatch, repos, db, capsys):
    client = serve_app(monkeypatch, repos, db)
    _, out, _ = create(capsys, db)
    r = client.get("/repos/myapp/tree", headers={"Authorization": f"Bearer {out.strip()}"})
    assert r.status_code == 200


def test_serve_no_auth(monkeypatch, repos, db):
    client = serve_app(monkeypatch, repos, db, "--no-auth")
    assert client.get("/repos/myapp/tree").status_code == 200
    from agentcommit.audit import recent
    assert recent(db) == []
