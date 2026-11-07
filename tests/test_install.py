import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from agentcommit import cli

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    subprocess.run(["git", "init", "-q", str(r)], check=True)
    return r


def settings_path(repo):
    return repo / ".claude" / "settings.json"


def install(repo, *extra):
    return cli.main(["install", "--repo", str(repo), *extra])


def bash_commands(settings, event):
    cmds = []
    for group in settings.get("hooks", {}).get(event, []):
        if group.get("matcher") == "Bash":
            for h in group.get("hooks", []):
                assert h["type"] == "command"
                cmds.append(h["command"])
    return cmds


def ours(cmds, module):
    return [c for c in cmds if f"agentcommit.{module}" in c]


def load(repo):
    return json.loads(settings_path(repo).read_text())


# ---------- fresh install ----------

def test_fresh_install(repo, capsys):
    assert install(repo) == 0
    s = load(repo)
    assert len(ours(bash_commands(s, "PreToolUse"), "hook_trailers")) == 1
    assert len(ours(bash_commands(s, "PostToolUse"), "hook_save")) == 1
    assert settings_path(repo).read_text().endswith("\n")


def test_installed_hook_command_runs(repo):
    install(repo)
    cmd = ours(bash_commands(load(repo), "PreToolUse"), "hook_trailers")[0]
    payload = {"session_id": "s1", "tool_name": "Bash", "tool_input": {"command": "git commit -m x"}}
    r = subprocess.run(["bash", "-c", cmd], input=json.dumps(payload), capture_output=True, text=True, cwd=repo)
    assert r.returncode == 0, r.stderr
    upd = json.loads(r.stdout)["hookSpecificOutput"]["updatedInput"]
    assert "Session-Id: s1" in upd["command"]


def test_default_repo_is_cwd_toplevel(repo, monkeypatch):
    sub = repo / "a" / "b"
    sub.mkdir(parents=True)
    monkeypatch.chdir(sub)
    assert cli.main(["install"]) == 0
    assert settings_path(repo).exists()


def test_not_a_repo(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    d = tmp_path / "plain"
    d.mkdir()
    monkeypatch.chdir(d)
    assert cli.main(["install"]) == 1
    assert capsys.readouterr().err.startswith("agentcommit: ")
    assert not (d / ".claude").exists()


# ---------- merge ----------

EXISTING = {
    "permissions": {"allow": ["Bash(npm test)"]},
    "model": "opus",
    "hooks": {
        "PreToolUse": [
            {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo pre-bash"}]},
            {"matcher": "Edit|Write", "hooks": [{"type": "command", "command": "echo pre-edit"}]},
        ],
        "Stop": [{"hooks": [{"type": "command", "command": "echo stop"}]}],
    },
}


def test_merge_keeps_existing(repo):
    settings_path(repo).parent.mkdir()
    settings_path(repo).write_text(json.dumps(EXISTING))
    assert install(repo) == 0
    s = load(repo)
    assert s["permissions"] == EXISTING["permissions"]
    assert s["model"] == "opus"
    assert s["hooks"]["Stop"] == EXISTING["hooks"]["Stop"]
    # original groups still first, in order, unchanged
    assert s["hooks"]["PreToolUse"][:2] == EXISTING["hooks"]["PreToolUse"]
    assert "echo pre-bash" in bash_commands(s, "PreToolUse")
    assert len(ours(bash_commands(s, "PreToolUse"), "hook_trailers")) == 1
    assert len(ours(bash_commands(s, "PostToolUse"), "hook_save")) == 1


def test_run_twice_no_duplicates(repo):
    install(repo)
    first = settings_path(repo).read_text()
    gi_first = (repo / ".gitignore").read_text()
    assert install(repo) == 0
    assert settings_path(repo).read_text() == first
    assert (repo / ".gitignore").read_text() == gi_first


def test_existing_hook_with_other_interpreter_not_duplicated(repo):
    settings_path(repo).parent.mkdir()
    settings_path(repo).write_text(json.dumps({"hooks": {"PreToolUse": [
        {"matcher": "Bash", "hooks": [{"type": "command", "command": "/old/python -m agentcommit.hook_trailers"}]}
    ]}}))
    install(repo)
    s = load(repo)
    assert len(ours(bash_commands(s, "PreToolUse"), "hook_trailers")) == 1
    assert len(ours(bash_commands(s, "PostToolUse"), "hook_save")) == 1


# ---------- dry run ----------

def test_dry_run_writes_nothing(repo, capsys):
    assert install(repo, "--dry-run") == 0
    out = capsys.readouterr().out
    s = json.loads(out)
    assert len(ours(bash_commands(s, "PreToolUse"), "hook_trailers")) == 1
    assert not (repo / ".claude").exists()
    assert not (repo / ".gitignore").exists()


def test_dry_run_with_existing(repo, capsys):
    settings_path(repo).parent.mkdir()
    original = json.dumps(EXISTING)
    settings_path(repo).write_text(original)
    assert install(repo, "--dry-run") == 0
    s = json.loads(capsys.readouterr().out)
    assert s["model"] == "opus"
    assert settings_path(repo).read_text() == original


# ---------- invalid settings ----------

@pytest.mark.parametrize(
    "content",
    ["{not json", "[]", '{"hooks": []}', '{"hooks": {"PreToolUse": {}}}'],
)
def test_invalid_settings_not_overwritten(repo, capsys, content):
    settings_path(repo).parent.mkdir()
    settings_path(repo).write_text(content)
    (repo / ".gitignore").write_text("node_modules/\n")
    assert install(repo) == 1
    assert capsys.readouterr().err.startswith("agentcommit: ")
    assert settings_path(repo).read_text() == content
    assert (repo / ".gitignore").read_text() == "node_modules/\n"


# ---------- .gitignore ----------

def test_gitignore_created(repo):
    install(repo)
    lines = (repo / ".gitignore").read_text().splitlines()
    assert ".agentcommit/" in lines


def test_gitignore_appended_without_newline(repo):
    (repo / ".gitignore").write_text("node_modules/\n*.log")
    install(repo)
    assert (repo / ".gitignore").read_text() == "node_modules/\n*.log\n.agentcommit/\n"


@pytest.mark.parametrize("existing", [".agentcommit/", ".agentcommit", "/.agentcommit/", "/.agentcommit"])
def test_gitignore_already_present(repo, existing):
    content = f"dist/\n{existing}\n"
    (repo / ".gitignore").write_text(content)
    install(repo)
    assert (repo / ".gitignore").read_text() == content


def test_db_actually_ignored(repo):
    install(repo)
    db = repo / ".agentcommit" / "provenance.db"
    db.parent.mkdir()
    db.write_text("x")
    r = subprocess.run(["git", "-C", str(repo), "check-ignore", "-q", str(db)])
    assert r.returncode == 0


# ---------- console script ----------

def test_console_script_declared():
    scripts = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["scripts"]
    assert scripts["agentcommit"] == "agentcommit.cli:main"
    assert scripts["why"] == "agentcommit.why:main"


def test_console_script_runs(repo):
    exe = Path(sys.executable).parent / "agentcommit"
    assert exe.exists(), "console script 'agentcommit' not installed"
    r = subprocess.run([str(exe), "install", "--repo", str(repo), "--dry-run"], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    json.loads(r.stdout)
