import json
import os
import subprocess

import pytest

from agentcommit import why
from agentcommit.provenance import Provenance, save_provenance, with_trailers
from agentcommit.store import get_session, open_store

SID = "11111111-2222-3333-4444-555555555555"
MODEL = "claude-opus-5-5"
ENV_BASE = dict(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")


def git(repo, *args, input=None):
    env = dict(os.environ)
    env.update(ENV_BASE, GIT_AUTHOR_NAME="Agent", GIT_AUTHOR_EMAIL="a@e.x",
               GIT_COMMITTER_NAME="Agent", GIT_COMMITTER_EMAIL="a@e.x")
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          text=True, env=env, input=input).stdout


def trailer(repo, key, rev="HEAD"):
    return git(repo, "log", "-1", f"--format=%(trailers:key={key},valueonly)", rev).strip()


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    return r


def commit_with(repo, message, filename="app.py", content="x = 1\n"):
    (repo / filename).write_text(content)
    git(repo, "add", filename)
    git(repo, "commit", "-q", "-F", "-", input=message)
    return git(repo, "rev-parse", "HEAD").strip()


# --- Provenance validation ---

def test_valid_provenance():
    p = Provenance(model=MODEL, session_id=SID, prompt="Fix it", tests="passed", transcript="t")
    assert p.session_id == SID


@pytest.mark.parametrize("tests", [None, "passed", "failed", "not_run"])
def test_allowed_tests_values(tests):
    Provenance(model=MODEL, session_id=SID, tests=tests)


@pytest.mark.parametrize("kwargs", [
    dict(model="", session_id=SID),
    dict(model=MODEL, session_id=""),
    dict(model=MODEL, session_id="abc\nSession-Id: evil"),
    dict(model="claude opus", session_id=SID),
    dict(model=MODEL, session_id=" " + SID),
    dict(model=MODEL, session_id=SID + " "),
    dict(model=MODEL, session_id=SID, tests="ok"),
    dict(model=MODEL, session_id=123),
    dict(model=MODEL, session_id=SID, prompt=5),
    dict(model=MODEL, session_id=SID, transcript=["x"]),
])
def test_invalid_provenance(kwargs):
    with pytest.raises(ValueError):
        Provenance(**kwargs)


# --- with_trailers ---

def test_trailers_added(repo):
    msg = with_trailers("Fix token refresh", Provenance(model=MODEL, session_id=SID))
    commit_with(repo, msg)
    assert trailer(repo, "Session-Id") == SID
    assert trailer(repo, "Agent-Model") == MODEL
    assert trailer(repo, "Tests") == ""
    assert git(repo, "log", "-1", "--format=%s").strip() == "Fix token refresh"


def test_tests_trailer(repo):
    msg = with_trailers("Fix", Provenance(model=MODEL, session_id=SID, tests="passed"))
    commit_with(repo, msg)
    assert trailer(repo, "Tests") == "passed"


def test_prompt_not_in_message():
    msg = with_trailers("Fix", Provenance(model=MODEL, session_id=SID, prompt="SECRET-PROMPT-TEXT"))
    assert "SECRET-PROMPT-TEXT" not in msg


def test_body_kept(repo):
    msg = with_trailers("Subject\n\nBody paragraph.", Provenance(model=MODEL, session_id=SID))
    commit_with(repo, msg)
    body = git(repo, "log", "-1", "--format=%B")
    assert body.startswith("Subject\n\nBody paragraph.\n")
    assert trailer(repo, "Session-Id") == SID


def test_existing_other_trailers_kept(repo):
    msg = with_trailers("Fix\n\nCo-Authored-By: Bob <b@e.x>", Provenance(model=MODEL, session_id=SID))
    commit_with(repo, msg)
    assert trailer(repo, "Co-Authored-By") == "Bob <b@e.x>"
    assert trailer(repo, "Session-Id") == SID
    assert trailer(repo, "Agent-Model") == MODEL


@pytest.mark.parametrize("key", ["Session-Id", "session-id", "Agent-Model", "Tests"])
def test_spoofed_trailer_rejected(key):
    with pytest.raises(ValueError):
        with_trailers(f"Fix\n\n{key}: forged", Provenance(model=MODEL, session_id=SID))


def test_works_outside_repo(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    msg = with_trailers("Fix", Provenance(model=MODEL, session_id=SID))
    assert f"Session-Id: {SID}" in msg
    assert f"Agent-Model: {MODEL}" in msg


# --- save_provenance ---

def stored(db):
    conn = open_store(db)
    try:
        return get_session(conn, SID)
    finally:
        conn.close()


def test_no_transcript_no_prompt_creates_nothing(tmp_path):
    db = tmp_path / "store" / "p.db"
    assert save_provenance(db, Provenance(model=MODEL, session_id=SID)) is False
    assert not db.exists()
    assert not db.parent.exists()


def test_transcript_saved(tmp_path):
    db = tmp_path / "p.db"
    assert save_provenance(db, Provenance(model=MODEL, session_id=SID, transcript="line1\nline2\n")) is True
    assert stored(db) == "line1\nline2\n"


def test_prompt_saved_as_first_jsonl_line(tmp_path):
    db = tmp_path / "p.db"
    save_provenance(db, Provenance(model=MODEL, session_id=SID, prompt="Fix the\nlogin bug",
                                   transcript='{"type": "x"}\n'))
    lines = stored(db).splitlines()
    assert json.loads(lines[0]) == {"type": "user", "message": {"role": "user", "content": "Fix the\nlogin bug"}}
    assert lines[1] == '{"type": "x"}'


def test_prompt_only_saved(tmp_path):
    db = tmp_path / "p.db"
    assert save_provenance(db, Provenance(model=MODEL, session_id=SID, prompt="Just a prompt")) is True
    lines = stored(db).splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["message"]["content"] == "Just a prompt"


def test_second_save_replaces(tmp_path):
    db = tmp_path / "p.db"
    save_provenance(db, Provenance(model=MODEL, session_id=SID, transcript="old\n"))
    save_provenance(db, Provenance(model=MODEL, session_id=SID, transcript="new\n"))
    assert stored(db) == "new\n"


# --- end to end with why ---

def test_why_finds_server_style_commit(repo, tmp_path, monkeypatch, capsys):
    db = tmp_path / "p.db"
    prov = Provenance(model=MODEL, session_id=SID, prompt="Add the x variable", tests="passed")
    sha = commit_with(repo, with_trailers("Add x", prov))
    save_provenance(db, prov)

    monkeypatch.setenv("AGENTCOMMIT_DB", str(db))
    monkeypatch.chdir(repo)
    code = why.main(["app.py:1"])
    out = capsys.readouterr().out
    assert code == 0
    assert sha in out
    assert SID in out
    assert MODEL in out
    assert "user: Add the x variable" in out
