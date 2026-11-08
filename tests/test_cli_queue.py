import os
import shlex
import subprocess
import sys
import time

import pytest

from agentcommit import cli, mergequeue
from agentcommit.gitwrite import build_commit

ENV_BASE = dict(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
PY = shlex.quote(sys.executable)


def ci_cmd(poison=None):
    """A CI command that fails when the poison file exists in the checkout."""
    if poison is None:
        return f"{PY} -c 'pass'"
    code = f"import pathlib, sys; sys.exit(1 if pathlib.Path({poison!r}).exists() else 0)"
    return f"{PY} -c {shlex.quote(code)}"


def git(repo, *args):
    env = dict(os.environ)
    env.update(ENV_BASE, GIT_AUTHOR_NAME="S", GIT_AUTHOR_EMAIL="s@e.x",
               GIT_COMMITTER_NAME="S", GIT_COMMITTER_EMAIL="s@e.x")
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True, encoding="utf-8", env=env).stdout


@pytest.fixture
def env(tmp_path):
    w = tmp_path / "work"
    w.mkdir()
    git(w, "init", "-q", "-b", "main")
    (w / "README.md").write_text("hi\n")
    git(w, "add", ".")
    git(w, "commit", "-q", "-m", "seed")
    root = tmp_path / "repos"
    root.mkdir()
    bare = root / "myapp.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(w), str(bare)], check=True,
                   env={**os.environ, **ENV_BASE})
    return {"root": root, "bare": bare, "db": tmp_path / "data" / "server.db"}


def main(env):
    return git(env["bare"], "rev-parse", "refs/heads/main").strip()


def has(env, path):
    return subprocess.run(["git", "-C", str(env["bare"]), "cat-file", "-e", f"main:{path}"],
                          capture_output=True).returncode == 0


def queue(env, name, filename):
    sha = build_commit(env["bare"], main(env), [{"write": filename, "content": name}], name, "A", "a@e.x")
    git(env["bare"], "update-ref", f"refs/heads/agent/{name}", sha)
    return mergequeue.enqueue(env["db"], repo="myapp", branch=f"agent/{name}", sha=sha)


def cmd(capsys, env, sub, *extra, ci=None):
    argv = ["queue", sub, "--repos-root", str(env["root"]), "--db", str(env["db"]),
            "--repo", "myapp", "--ci-command", ci or ci_cmd(), *extra]
    code = cli.main(argv)
    out, err = capsys.readouterr()
    return code, out, err


def fields(line):
    return dict(part.split("=", 1) for part in line.split())


# --- queue run ---

def test_run_once(capsys, env):
    good = queue(env, "good", "good.txt")
    bad = queue(env, "bad", "bad.txt")
    code, out, _ = cmd(capsys, env, "run", ci=ci_cmd("bad.txt"))
    assert code == 0
    f = fields(out.strip())
    assert f["processed"] == "2" and f["merged"] == "1" and f["rejected"] == "1"
    assert f["main"] == main(env)
    assert int(f["ci_runs"]) >= 2
    assert has(env, "good.txt") and not has(env, "bad.txt")
    assert mergequeue.get(env["db"], good.id).status == "merged"
    assert mergequeue.get(env["db"], bad.id).status == "rejected"


def test_run_empty_queue(capsys, env):
    code, out, _ = cmd(capsys, env, "run")
    assert code == 0
    f = fields(out.strip())
    assert f["processed"] == "0" and f["main"] == "-"


def test_run_batch_size(capsys, env):
    queue(env, "a", "a.txt")
    queue(env, "b", "b.txt")
    _, out, _ = cmd(capsys, env, "run", "--batch-size", "1")
    assert fields(out.strip())["processed"] == "1"


def test_run_requeues_stuck_entries(capsys, env):
    e = queue(env, "a", "a.txt")
    mergequeue.next_batch(env["db"], "myapp", 1)          # simulate a crash mid-batch
    code, out, err = cmd(capsys, env, "run")
    assert code == 0
    assert "requeued 1" in err
    assert mergequeue.get(env["db"], e.id).status == "merged"


def test_run_loop(capsys, env, monkeypatch):
    e = queue(env, "a", "a.txt")
    sleeps = []

    def fake_sleep(seconds):
        sleeps.append(seconds)
        raise KeyboardInterrupt

    monkeypatch.setattr(time, "sleep", fake_sleep)
    code, out, _ = cmd(capsys, env, "run", "--loop", "--interval", "5")
    assert code == 0
    assert sleeps == [5]
    lines = out.strip().splitlines()
    assert len(lines) == 1 and fields(lines[0])["merged"] == "1"
    assert mergequeue.get(env["db"], e.id).status == "merged"


@pytest.mark.parametrize("extra", [
    ["--batch-size", "0"], ["--batch-size", "x"], ["--interval", "0"], ["--ci-timeout", "0"],
])
def test_run_bad_numbers(capsys, env, extra):
    code, out, err = cmd(capsys, env, "run", *extra)
    assert code == 1 and out == "" and err.startswith("agentcommit: ")


def test_run_unknown_repo(capsys, env):
    code = cli.main(["queue", "run", "--repos-root", str(env["root"]), "--db", str(env["db"]),
                     "--repo", "nope", "--ci-command", ci_cmd()])
    _, err = capsys.readouterr()
    assert code == 1 and err.startswith("agentcommit: ")


def test_run_empty_ci_command(capsys, env):
    code, _, err = cmd(capsys, env, "run", ci="   ")
    assert code == 1 and err.startswith("agentcommit: ")


# --- queue rollback ---

def land(capsys, env, *names):
    for n in names:
        queue(env, n, f"{n}.txt")
    code, out, _ = cmd(capsys, env, "run", "--batch-size", str(len(names)))
    assert code == 0 and fields(out.strip())["merged"] == str(len(names))


def test_rollback_ok(capsys, env):
    land(capsys, env, "a", "b")
    before = main(env)
    code, out, _ = cmd(capsys, env, "rollback")
    assert code == 0
    f = fields(out.strip())
    assert f == {"status": "ok", "entry": "-", "revert": "-", "ci_runs": "1"}
    assert main(env) == before


def test_rollback_reverts(capsys, env):
    land(capsys, env, "a", "b", "c")
    code, out, _ = cmd(capsys, env, "rollback", ci=ci_cmd("b.txt"))
    assert code == 0
    f = fields(out.strip())
    assert f["status"] == "reverted"
    assert f["revert"] == main(env)
    assert mergequeue.get(env["db"], f["entry"]).status == "reverted"
    assert not has(env, "b.txt") and has(env, "a.txt") and has(env, "c.txt")


def test_rollback_not_found_exit_2(capsys, env):
    land(capsys, env, "a", "b")
    code, out, _ = cmd(capsys, env, "rollback", "--window", "1", ci=ci_cmd("a.txt"))
    assert code == 2
    assert fields(out.strip())["status"] == "not_found"


def test_rollback_bad_window(capsys, env):
    code, out, err = cmd(capsys, env, "rollback", "--window", "0")
    assert code == 1 and out == "" and err.startswith("agentcommit: ")
