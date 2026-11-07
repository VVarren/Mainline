import json
import os
import subprocess
import sys

import pytest

from agentcommit.hook_trailers import is_git_commit
from agentcommit.store import get_session, open_store


def run_hook(stdin, db, cwd=None):
    env = dict(os.environ)
    env["AGENTCOMMIT_DB"] = str(db)
    return subprocess.run(
        [sys.executable, "-m", "agentcommit.hook_save"],
        input=stdin, capture_output=True, text=True, env=env, cwd=cwd,
    )


def payload(transcript_path, command="git commit -m x", tool="Bash", sid="sess-1", cwd=None):
    p = {
        "session_id": sid,
        "transcript_path": str(transcript_path),
        "hook_event_name": "PostToolUse",
        "tool_name": tool,
        "tool_input": {"command": command},
        "tool_response": {"stdout": "", "stderr": ""},
    }
    if cwd is not None:
        p["cwd"] = str(cwd)
    return json.dumps(p)


def saved(db, sid="sess-1"):
    if not db.exists():
        return None
    conn = open_store(db)
    try:
        return get_session(conn, sid)
    finally:
        conn.close()


@pytest.fixture
def transcript(tmp_path):
    t = tmp_path / "session.jsonl"
    t.write_text('{"type":"user","message":"hi"}\n{"type":"assistant","message":"committing"}\n')
    return t


def test_is_git_commit():
    assert is_git_commit("git add . && git commit -m x")
    assert is_git_commit("git -C p commit -am x")
    assert not is_git_commit("git log --grep commit")
    assert not is_git_commit('echo "git commit"')


def test_commit_saves_transcript(tmp_path, transcript):
    db = tmp_path / "db" / "p.db"
    r = run_hook(payload(transcript, cwd=tmp_path), db)
    assert r.returncode == 0, r.stderr
    assert r.stdout == ""
    assert saved(db) == transcript.read_text()


def test_chained_commit_saves(tmp_path, transcript):
    db = tmp_path / "p.db"
    run_hook(payload(transcript, command="git add . && git commit -m x"), db)
    assert saved(db) == transcript.read_text()


def test_second_commit_updates(tmp_path, transcript):
    db = tmp_path / "p.db"
    run_hook(payload(transcript), db)
    transcript.write_text(transcript.read_text() + '{"type":"user","message":"more"}\n')
    run_hook(payload(transcript), db)
    assert saved(db) == transcript.read_text()


def test_non_commit_does_not_save(tmp_path, transcript):
    db = tmp_path / "p.db"
    r = run_hook(payload(transcript, command="git status"), db)
    assert r.returncode == 0
    assert saved(db) is None


def test_other_tool_does_not_save(tmp_path, transcript):
    db = tmp_path / "p.db"
    r = run_hook(payload(transcript, tool="Write"), db)
    assert r.returncode == 0
    assert saved(db) is None


def test_large_transcript(tmp_path):
    t = tmp_path / "big.jsonl"
    t.write_text(('{"type":"assistant","text":"' + "y" * 2000 + '"}\n') * 2500)  # ~5 MB
    db = tmp_path / "p.db"
    r = run_hook(payload(t), db)
    assert r.returncode == 0, r.stderr
    assert saved(db) == t.read_text()


def test_missing_transcript_exits_zero(tmp_path):
    db = tmp_path / "p.db"
    r = run_hook(payload(tmp_path / "nope.jsonl"), db)
    assert r.returncode == 0
    assert r.stdout == ""
    assert saved(db) is None


def test_unreadable_transcript_exits_zero(tmp_path):
    db = tmp_path / "p.db"
    r = run_hook(payload(tmp_path), db)  # a directory, not a file
    assert r.returncode == 0
    assert saved(db) is None


def test_unwritable_db_exits_zero(tmp_path, transcript):
    blocker = tmp_path / "file.txt"
    blocker.write_text("x")
    r = run_hook(payload(transcript), blocker / "sub" / "p.db")
    assert r.returncode == 0
    assert r.stdout == ""


@pytest.mark.parametrize(
    "raw",
    ["", "not json", "[]", '{"tool_name": "Bash"}',
     '{"tool_name": "Bash", "tool_input": {"command": "git commit -m x"}, "session_id": "s"}'],
)
def test_bad_input_exits_zero(tmp_path, raw):
    r = run_hook(raw, tmp_path / "p.db")
    assert r.returncode == 0
    assert r.stdout == ""
