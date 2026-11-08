import os
import subprocess
from pathlib import Path

import pytest

from agentcommit import why
from agentcommit.store import open_store, save_session

SID = "11111111-2222-3333-4444-555555555555"
MODEL = "claude-opus-5-5"


def git(repo, *args, author="Alice Agent", date="2026-01-02T03:04:05+00:00"):
    env = dict(os.environ)
    env.update(
        GIT_AUTHOR_NAME=author, GIT_AUTHOR_EMAIL="a@e.x", GIT_AUTHOR_DATE=date,
        GIT_COMMITTER_NAME=author, GIT_COMMITTER_EMAIL="a@e.x", GIT_COMMITTER_DATE=date,
        GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
    )
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=env
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-q")
    # Agent commit: lines 1-3 of app.py
    (r / "app.py").write_text("a = 1\nb = 2\nc = 3\n")
    git(r, "add", "app.py")
    git(r, "commit", "-q", "-m", "agent change",
        "--trailer", f"Session-Id: {SID}", "--trailer", f"Agent-Model: {MODEL}")
    agent_hash = git(r, "rev-parse", "HEAD")
    # Human commit: appends line 4
    (r / "app.py").write_text("a = 1\nb = 2\nc = 3\nd = 4\n")
    git(r, "commit", "-q", "-am", "human change", author="Bob Human", date="2026-02-03T04:05:06+00:00")
    human_hash = git(r, "rev-parse", "HEAD")

    db = tmp_path / "store" / "p.db"
    monkeypatch.setenv("AGENTCOMMIT_DB", str(db))
    monkeypatch.chdir(r)
    return {"path": r, "agent": agent_hash, "human": human_hash, "db": db}


def save_transcript(db, text):
    conn = open_store(db)
    save_session(conn, SID, text)
    conn.close()


def transcript_lines(n=100):
    return "".join(f"entry-{i:03d}\n" for i in range(n))


def run(capsys, *argv):
    code = why.main(list(argv))
    out, err = capsys.readouterr()
    return code, out, err


# ---------- agent commit ----------

def test_agent_line_shows_commit_info_and_transcript(repo, capsys):
    save_transcript(repo["db"], transcript_lines())
    code, out, err = run(capsys, "app.py:2")
    assert code == 0, err
    assert repo["agent"] in out
    assert "Alice Agent" in out
    assert "2026-01-02" in out
    assert MODEL in out
    assert SID in out
    # default: last 40 lines
    assert "entry-099" in out
    assert "entry-060" in out
    assert "entry-059" not in out


def test_lines_option(repo, capsys):
    save_transcript(repo["db"], transcript_lines())
    code, out, _ = run(capsys, "app.py:1", "--lines", "5")
    assert code == 0
    assert "entry-095" in out and "entry-099" in out
    assert "entry-094" not in out


def test_transcript_missing_from_store(repo, capsys):
    save_transcript(repo["db"], "x")  # DB exists, but different session below
    conn = open_store(repo["db"])
    conn.execute("DELETE FROM sessions")
    conn.commit()
    conn.close()
    code, out, _ = run(capsys, "app.py:1")
    assert code == 0
    assert "transcript not found" in out.lower()
    assert repo["agent"] in out
    assert SID in out


def test_missing_db_is_not_created(repo, capsys):
    assert not repo["db"].exists()
    code, out, _ = run(capsys, "app.py:1")
    assert code == 0
    assert "transcript not found" in out.lower()
    assert not repo["db"].exists()
    assert not repo["db"].parent.exists()


def test_absolute_path_from_outside_repo(repo, capsys, tmp_path, monkeypatch):
    save_transcript(repo["db"], transcript_lines())
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    code, out, err = run(capsys, f"{repo['path'] / 'app.py'}:3")
    assert code == 0, err
    assert repo["agent"] in out


def test_line_moved_by_human_still_traces_agent(repo, capsys):
    # Human inserts a line at the top; agent's "a = 1" is now line 2.
    (repo["path"] / "app.py").write_text("# header\na = 1\nb = 2\nc = 3\nd = 4\n")
    git(repo["path"], "commit", "-q", "-am", "add header", author="Bob Human")
    code, out, _ = run(capsys, "app.py:2")
    assert code == 0
    assert repo["agent"] in out


# ---------- human commit ----------

def test_human_line(repo, capsys):
    code, out, _ = run(capsys, "app.py:4")
    assert code == 0
    assert "human commit by Bob Human" in out
    assert SID not in out


# ---------- uncommitted ----------

def test_uncommitted_line(repo, capsys):
    (repo["path"] / "app.py").write_text("a = 1\nb = 2\nc = 3\nd = 4\ne = 5\n")
    code, out, _ = run(capsys, "app.py:5")
    assert code == 0
    assert "not committed yet" in out.lower()


# ---------- errors ----------

@pytest.mark.parametrize(
    "target",
    ["app.py", "app.py:abc", "app.py:0", "app.py:-1", "app.py:", "app.py:99",
     "nope.py:1", "untracked.py:1"],
)
def test_errors_exit_1(repo, capsys, target):
    (repo["path"] / "untracked.py").write_text("x = 1\n")
    code, out, err = run(capsys, target)
    assert code == 1
    assert err.startswith("why: ")
    assert "Traceback" not in err


def test_file_outside_any_repo(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    d = tmp_path / "plain"
    d.mkdir()
    (d / "f.py").write_text("x\n")
    monkeypatch.chdir(d)
    code, _, err = run(capsys, "f.py:1")
    assert code == 1
    assert err.startswith("why: ")


@pytest.mark.parametrize("n", ["0", "-3", "abc"])
def test_bad_lines_option(repo, capsys, n):
    try:
        code = why.main(["app.py:1", "--lines", n])
    except SystemExit as e:  # argparse type errors exit 2; spec wants 1
        code = e.code
    assert code == 1


# ---------- usage (task 01 behaviour kept) ----------

def test_no_args_prints_usage(capsys):
    code, out, _ = run(capsys)
    assert code in (0, None)
    assert "why <file>:<line>" in out


# ---------- readable transcript ----------

import json


def jl(*entries):
    return "".join(json.dumps(e) + "\n" for e in entries)


def user(content, **extra):
    return {"type": "user", "message": {"role": "user", "content": content}, **extra}


def assistant(*blocks, **extra):
    return {"type": "assistant", "message": {"role": "assistant", "content": list(blocks)}, **extra}


def test_transcript_shows_conversation_only(repo, capsys):
    save_transcript(repo["db"], jl(
        {"type": "api-request", "params": {"model": "x", "huge": "SECRET-NOISE"}},
        {"type": "file-history-snapshot", "snapshot": {}},
        {"type": "attachment", "attachment": {"type": "environment"}},
        user("please add a README line"),
        assistant({"type": "thinking", "thinking": "hidden-thoughts"}),
        assistant({"type": "text", "text": "Adding it now."}),
        assistant({"type": "tool_use", "id": "t1", "name": "Bash",
                   "input": {"command": "echo hi >> README.md", "description": "Append"}}),
        user([{"type": "tool_result", "tool_use_id": "t1", "content": "ok-output"}]),
        user("meta stuff", isMeta=True),
        assistant({"type": "text", "text": "subagent-chatter"}, isSidechain=True),
    ))
    code, out, err = run(capsys, "app.py:1")
    assert code == 0, err
    assert "please add a README line" in out
    assert "Adding it now." in out
    assert "Bash" in out and "echo hi >> README.md" in out
    assert "ok-output" in out
    for noise in ("SECRET-NOISE", "file-history-snapshot", "hidden-thoughts",
                  "meta stuff", "subagent-chatter", '{"type"'):
        assert noise not in out


def test_long_entries_are_shortened(repo, capsys):
    save_transcript(repo["db"], jl(
        user("start " + "x" * 5000),
        user([{"type": "tool_result", "tool_use_id": "t", "content": "line1\n" + "y" * 5000}]),
    ))
    code, out, _ = run(capsys, "app.py:1")
    assert code == 0
    assert "start" in out and "line1" in out
    assert max(len(l) for l in out.splitlines()) <= 300


def test_system_reminders_removed_from_text(repo, capsys):
    save_transcript(repo["db"], jl(
        user("<system-reminder>\nbig hidden context\n</system-reminder>do the thing"),
    ))
    code, out, _ = run(capsys, "app.py:1")
    assert "do the thing" in out
    assert "big hidden context" not in out


def test_lines_counts_conversation_entries(repo, capsys):
    entries = []
    for i in range(10):
        entries.append({"type": "api-request", "params": {}})
        entries.append(user(f"prompt-{i:02d}"))
    save_transcript(repo["db"], jl(*entries))
    code, out, _ = run(capsys, "app.py:1", "--lines", "3")
    assert code == 0
    assert "prompt-07" in out and "prompt-09" in out
    assert "prompt-06" not in out


def test_tool_result_list_content(repo, capsys):
    save_transcript(repo["db"], jl(
        user([{"type": "tool_result", "tool_use_id": "t",
               "content": [{"type": "text", "text": "nested-result"}]}]),
    ))
    _, out, _ = run(capsys, "app.py:1")
    assert "nested-result" in out
