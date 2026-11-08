import os
import shutil
import sqlite3
import subprocess

import pytest
from fastapi.testclient import TestClient

from agentcommit import cli
from agentcommit.pushretry import clear, pending, record_failure, retry, scrub
from agentcommit.server import create_app
from agentcommit.upstream import ensure_mirror

ENV_BASE = dict(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
SID = "11111111-2222-3333-4444-555555555555"


def git(repo, *args):
    env = dict(os.environ)
    env.update(ENV_BASE, GIT_AUTHOR_NAME="H", GIT_AUTHOR_EMAIL="h@e.x",
               GIT_COMMITTER_NAME="H", GIT_COMMITTER_EMAIL="h@e.x")
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True, encoding="utf-8", env=env).stdout


def ref(repo, name):
    r = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", name],
                       capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else None


@pytest.fixture
def env(tmp_path):
    w = tmp_path / "work"
    w.mkdir()
    git(w, "init", "-q", "-b", "main")
    (w / "README.md").write_text("hello\n")
    git(w, "add", ".")
    git(w, "commit", "-q", "-m", "seed")
    github = tmp_path / "github" / "myapp.git"
    github.parent.mkdir()
    subprocess.run(["git", "clone", "-q", "--bare", str(w), str(github)], check=True,
                   env={**os.environ, **ENV_BASE})
    root = tmp_path / "repos"
    mirror = ensure_mirror(root, "myapp", str(github))
    db = tmp_path / "data" / "server.db"
    client = TestClient(create_app(root, db, upstream=True))
    return {"github": github, "hidden": tmp_path / "github" / "hidden.git", "mirror": mirror,
            "root": root, "db": db, "client": client}


def github_down(env):
    shutil.move(str(env["github"]), str(env["hidden"]))


def github_up(env):
    shutil.move(str(env["hidden"]), str(env["github"]))


def commit(env, branch="agent/fix", filename="a.txt", base=None):
    b = base or ref(env["mirror"], "refs/heads/main")
    r = env["client"].post("/repos/myapp/changes", json={
        "branch": branch, "base": b, "ops": [{"write": filename, "content": filename}],
        "message": "change", "provenance": {"model": "m", "session_id": SID}})
    assert r.status_code == 201, r.text
    return r.json()


# --- scrub ---

def test_scrub_removes_credentials():
    text = "fatal: unable to access 'https://bob:ghp_SECRET123@github.com/x.git/': 403 ac_0123456789abcdef_s3cr3t-x end"
    out = scrub(text)
    assert "ghp_SECRET123" not in out and "bob" not in out
    assert "s3cr3t" not in out and "ac_***" in out
    assert "://***@github.com" in out


def test_scrub_truncates():
    assert len(scrub("x" * 2000)) == 500


# --- store ---

@pytest.fixture
def db(tmp_path):
    return tmp_path / "d" / "server.db"


def test_record_and_pending(db):
    record_failure(db, "myapp", "agent/b", "boom 1")
    record_failure(db, "myapp", "agent/a", "boom")
    record_failure(db, "myapp", "agent/b", "boom 2")
    rows = pending(db, "myapp")
    assert [r["branch"] for r in rows] == ["agent/a", "agent/b"]
    assert rows[1]["attempts"] == 2 and rows[1]["last_error"] == "boom 2"
    assert set(rows[0]) == {"branch", "last_error", "attempts", "updated_at"}
    assert pending(db, "other") == []


def test_record_scrubs(db):
    record_failure(db, "myapp", "agent/a", "https://u:tok@host/x")
    assert "tok" not in pending(db, "myapp")[0]["last_error"]


def test_clear(db):
    record_failure(db, "myapp", "agent/a", "x")
    assert clear(db, "myapp", "agent/a") is True
    assert clear(db, "myapp", "agent/a") is False
    assert pending(db, "myapp") == []


def test_missing_db(db):
    assert pending(db, "myapp") == []
    assert clear(db, "myapp", "agent/a") is False
    assert not db.exists()


def test_db_without_table(db):
    db.parent.mkdir(parents=True)
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE tokens (id TEXT)")
    c.commit()
    c.close()
    assert pending(db, "myapp") == []
    assert clear(db, "myapp", "agent/a") is False


# --- server records failures ---

def test_server_records_failed_push(env):
    github_down(env)
    d = commit(env)
    assert d["pushed"] is False
    rows = pending(env["db"], "myapp")
    assert [r["branch"] for r in rows] == ["agent/fix"] and rows[0]["attempts"] == 1


def test_successful_push_clears(env):
    github_down(env)
    first = commit(env)
    github_up(env)
    second = commit(env, filename="b.txt", base=first["sha"])
    assert second["pushed"] is True
    assert pending(env["db"], "myapp") == []


# --- retry ---

def test_retry_pushes_current_tip(env):
    github_down(env)
    first = commit(env)
    second = commit(env, filename="b.txt", base=first["sha"])
    github_up(env)
    results = retry(env["mirror"], env["db"], "myapp")
    assert results == [{"branch": "agent/fix", "status": "pushed", "error": None}]
    assert ref(env["github"], "refs/heads/agent/fix") == second["sha"]
    assert pending(env["db"], "myapp") == []


def test_retry_still_failing(env):
    github_down(env)
    commit(env)
    results = retry(env["mirror"], env["db"], "myapp")
    assert results[0]["status"] == "failed" and results[0]["error"]
    assert pending(env["db"], "myapp")[0]["attempts"] == 2


def test_retry_gone(env):
    github_down(env)
    commit(env)
    git(env["mirror"], "update-ref", "-d", "refs/heads/agent/fix")
    assert retry(env["mirror"], env["db"], "myapp") == [{"branch": "agent/fix", "status": "gone", "error": None}]
    assert pending(env["db"], "myapp") == []


def test_retry_nothing_pending(env):
    assert retry(env["mirror"], env["db"], "myapp") == []


# --- CLI ---

def run(capsys, env, repo="myapp"):
    code = cli.main(["push-retry", "--repos-root", str(env["root"]), "--db", str(env["db"]), "--repo", repo])
    out, err = capsys.readouterr()
    return code, out, err


def test_cli_success(capsys, env):
    github_down(env)
    commit(env)
    github_up(env)
    code, out, _ = run(capsys, env)
    assert code == 0 and out.strip() == "pushed agent/fix"


def test_cli_failure_exit_2(capsys, env):
    github_down(env)
    commit(env)
    code, out, _ = run(capsys, env)
    assert code == 2 and out.startswith("failed agent/fix: ")


def test_cli_nothing(capsys, env):
    assert run(capsys, env) == (0, "", "")


def test_cli_unknown_repo(capsys, env):
    code, out, err = run(capsys, env, repo="nope")
    assert code == 1 and out == "" and err.startswith("agentcommit: ")
