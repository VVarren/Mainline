import json
import os
import shlex
import subprocess
import sys

import pytest

from agentcommit.hook_trailers import add_trailers

SID = "abc-123"
MODEL = "claude-opus-5-5"
T_SID = f'--trailer "Session-Id: {SID}"'
T_MODEL = f'--trailer "Agent-Model: {MODEL}"'


def has_trailers(cmd):
    return T_SID in cmd and T_MODEL in cmd


# ---------- unit: commits get trailers ----------

@pytest.mark.parametrize(
    "cmd",
    [
        'git commit -m "msg"',
        'git commit -am "msg"',
        'git -C some/path commit -m "msg"',
        "git -c user.name=x commit -m msg",
        "git --no-pager commit -m msg",
        "git commit",
    ],
)
def test_commit_forms_get_trailers(cmd):
    out = add_trailers(cmd, SID, MODEL)
    assert has_trailers(out)
    assert out.count("Session-Id:") == 1
    assert out.startswith(cmd.split(" commit")[0])


def test_message_text_preserved():
    out = add_trailers('git commit -m "fix: the && thing; ok"', SID, MODEL)
    assert '"fix: the && thing; ok"' in out
    assert has_trailers(out)
    # Trailers must not be injected inside the quoted message.
    tokens = shlex.split(out)
    assert "fix: the && thing; ok" in tokens
    assert f"Session-Id: {SID}" in tokens


def test_chained_with_and():
    cmd = "git add . && git commit -m x"
    out = add_trailers(cmd, SID, MODEL)
    assert out.startswith("git add . && git commit -m x")
    assert has_trailers(out)
    left, right = out.split("&&", 1)
    assert "--trailer" not in left


def test_commit_followed_by_other_command():
    cmd = "git commit -m x && git push"
    out = add_trailers(cmd, SID, MODEL)
    commit_part, push_part = out.split("&&", 1)
    assert has_trailers(commit_part)
    assert "--trailer" not in push_part
    assert push_part.strip() == "git push"


# ---------- unit: unchanged ----------

@pytest.mark.parametrize(
    "cmd",
    [
        "git status",
        "git log --grep commit",
        'echo "git commit"',
        "git commit-tree HEAD^{tree}",
        "ls -la",
        "",
    ],
)
def test_non_commits_unchanged(cmd):
    assert add_trailers(cmd, SID, MODEL) == cmd


def test_existing_trailers_not_added_twice():
    once = add_trailers('git commit -m "msg"', SID, MODEL)
    assert add_trailers(once, SID, MODEL) == once


def test_existing_foreign_session_trailer_unchanged():
    cmd = 'git commit -m m --trailer "Session-Id: other"'
    assert add_trailers(cmd, SID, MODEL) == cmd


@pytest.mark.parametrize(
    "sid,model",
    [
        (SID, 'x"; rm -rf ~; echo "'),
        ("a b", MODEL),
        ("$(whoami)", MODEL),
        ("", MODEL),
        (SID, ""),
    ],
)
def test_unsafe_values_leave_command_unchanged(sid, model):
    cmd = "git commit -m x"
    assert add_trailers(cmd, sid, model) == cmd


def test_unbalanced_quotes_unchanged():
    cmd = 'git commit -m "oops'
    assert add_trailers(cmd, SID, MODEL) == cmd


# ---------- main(): hook JSON ----------

def run_hook(payload, env_model=None, raw=None):
    env = dict(os.environ)
    env.pop("AGENTCOMMIT_MODEL", None)
    if env_model is not None:
        env["AGENTCOMMIT_MODEL"] = env_model
    stdin = raw if raw is not None else json.dumps(payload)
    return subprocess.run(
        [sys.executable, "-m", "agentcommit.hook_trailers"],
        input=stdin,
        capture_output=True,
        text=True,
        env=env,
    )


def bash_payload(command, **extra):
    return {
        "session_id": SID,
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": command, **extra},
    }


def test_main_rewrites_commit():
    r = run_hook(bash_payload('git commit -m "hi"', description="commit it", timeout=5000), env_model=MODEL)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    hso = out["hookSpecificOutput"]
    assert hso["hookEventName"] == "PreToolUse"
    assert hso.get("permissionDecision") != "allow"
    upd = hso["updatedInput"]
    assert has_trailers(upd["command"])
    assert upd["description"] == "commit it"
    assert upd["timeout"] == 5000


def test_main_model_defaults_to_unknown():
    r = run_hook(bash_payload("git commit -m hi"))
    upd = json.loads(r.stdout)["hookSpecificOutput"]["updatedInput"]
    assert '--trailer "Agent-Model: unknown"' in upd["command"]


def test_main_no_output_for_non_commit():
    r = run_hook(bash_payload("git status"), env_model=MODEL)
    assert r.returncode == 0
    assert r.stdout.strip() == ""


def test_main_no_output_for_other_tools():
    payload = {"session_id": SID, "tool_name": "Write", "tool_input": {"command": "git commit -m x"}}
    r = run_hook(payload, env_model=MODEL)
    assert r.returncode == 0
    assert r.stdout.strip() == ""


@pytest.mark.parametrize("raw", ["", "not json", "[]", '{"tool_name": "Bash"}', '{"tool_name": "Bash", "tool_input": "x"}'])
def test_main_bad_input_exits_zero(raw):
    r = run_hook(None, raw=raw)
    assert r.returncode == 0
    assert r.stdout.strip() == ""


# ---------- end-to-end in a temp repo ----------

@pytest.fixture
def repo(tmp_path):
    env = dict(os.environ)
    env.update(
        GIT_AUTHOR_NAME="T", GIT_AUTHOR_EMAIL="t@e.x",
        GIT_COMMITTER_NAME="T", GIT_COMMITTER_EMAIL="t@e.x",
        GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
    )
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, env=env)
    return tmp_path, env


def last_message(path, env):
    return subprocess.run(
        ["git", "-C", str(path), "log", "-1", "--format=%B"],
        capture_output=True, text=True, check=True, env=env,
    ).stdout


def test_e2e_chained_add_and_commit(repo):
    path, env = repo
    (path / "a.txt").write_text("a\n")
    cmd = add_trailers('git add . && git commit -q -m "first commit"', SID, MODEL)
    subprocess.run(["bash", "-c", cmd], cwd=path, env=env, check=True)
    msg = last_message(path, env)
    assert "first commit" in msg
    assert f"Session-Id: {SID}" in msg
    assert f"Agent-Model: {MODEL}" in msg


def test_e2e_dash_c_and_am(repo, tmp_path_factory):
    path, env = repo
    (path / "a.txt").write_text("a\n")
    subprocess.run(["git", "-C", str(path), "add", "."], check=True, env=env)
    subprocess.run(["git", "-C", str(path), "commit", "-q", "-m", "init"], check=True, env=env)
    (path / "a.txt").write_text("b\n")
    elsewhere = tmp_path_factory.mktemp("elsewhere")
    cmd = add_trailers(f'git -C {shlex.quote(str(path))} commit -q -am "second"', SID, MODEL)
    subprocess.run(["bash", "-c", cmd], cwd=elsewhere, env=env, check=True)
    msg = last_message(path, env)
    assert "second" in msg
    assert f"Session-Id: {SID}" in msg
