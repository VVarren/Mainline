import os
import shlex
import subprocess
import sys

import pytest

from agentcommit.ci import CIResult, CommandCI, FakeCI

ENV_BASE = dict(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
PY = shlex.quote(sys.executable)


def py(code):
    return f"{PY} -c {shlex.quote(code)}"


def git(repo, *args):
    env = dict(os.environ)
    env.update(ENV_BASE, GIT_AUTHOR_NAME="S", GIT_AUTHOR_EMAIL="s@e.x",
               GIT_COMMITTER_NAME="S", GIT_COMMITTER_EMAIL="s@e.x")
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True, encoding="utf-8", env=env).stdout


@pytest.fixture
def repo(tmp_path):
    w = tmp_path / "work"
    w.mkdir()
    git(w, "init", "-q", "-b", "main")
    (w / "README.md").write_text("hi\n")
    git(w, "add", ".")
    git(w, "commit", "-q", "-m", "one")
    first = git(w, "rev-parse", "HEAD").strip()
    (w / "ok.txt").write_text("ok\n")
    git(w, "add", ".")
    git(w, "commit", "-q", "-m", "two")
    second = git(w, "rev-parse", "HEAD").strip()
    bare = tmp_path / "repo.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(w), str(bare)], check=True,
                   env={**os.environ, **ENV_BASE})
    return {"bare": bare, "first": first, "second": second}


def worktrees(bare):
    out = subprocess.run(["git", "-C", str(bare), "worktree", "list", "--porcelain"],
                         capture_output=True, text=True).stdout
    return [l for l in out.splitlines() if l.startswith("worktree ")]


# --- FakeCI ---

def test_fake_passes_by_default():
    ci = FakeCI(duration=7.5)
    r = ci.run("repo", "abc", changes=("a", "b"))
    assert r == CIResult(passed=True, log="PASS", duration=7.5)
    assert ci.runs == [{"repo": "repo", "sha": "abc", "changes": ("a", "b")}]


def test_fake_fails_predicate():
    ci = FakeCI(fails=lambda changes: "bad" in changes)
    assert ci.run("r", "s", changes=("ok", "bad")).passed is False
    assert ci.run("r", "s", changes=("ok", "bad")).log == "FAIL"
    assert ci.run("r", "s", changes=("ok",)).passed is True
    assert len(ci.runs) == 3


def test_fake_changes_default_empty():
    ci = FakeCI()
    ci.run("r", "s")
    assert ci.runs[0]["changes"] == ()


def test_fake_flakes_are_deterministic():
    ci1, ci2 = FakeCI(flake_rate=0.3, seed=42), FakeCI(flake_rate=0.3, seed=42)
    seq1 = [ci1.run("r", "s").passed for _ in range(50)]
    seq2 = [ci2.run("r", "s").passed for _ in range(50)]
    assert seq1 == seq2
    assert True in seq1 and False in seq1
    ci3 = FakeCI(flake_rate=0.3, seed=7)
    assert [ci3.run("r", "s").passed for _ in range(50)] != seq1


def test_fake_flake_log():
    ci = FakeCI(flake_rate=1.0)
    r = ci.run("r", "s")
    assert r.passed is False and r.log == "FAIL (flaky)"


def test_fake_draws_every_run():
    # a real failure still consumes a random draw, so later results don't shift
    ci_a = FakeCI(fails=lambda c: c == ("bad",), flake_rate=0.5, seed=3)
    ci_b = FakeCI(flake_rate=0.5, seed=3)
    ci_a.run("r", "s", changes=("bad",))
    ci_b.run("r", "s", changes=("x",))
    assert [ci_a.run("r", "s").passed for _ in range(20)] == [ci_b.run("r", "s").passed for _ in range(20)]


def test_fake_zero_flake_never_flakes():
    ci = FakeCI(flake_rate=0.0, seed=1)
    assert all(ci.run("r", "s").passed for _ in range(100))


@pytest.mark.parametrize("rate", [-0.1, 1.1])
def test_fake_bad_rate(rate):
    with pytest.raises(ValueError):
        FakeCI(flake_rate=rate)


# --- CommandCI ---

def test_command_pass(repo):
    r = CommandCI(py("print('hello'); import sys; sys.exit(0)")).run(repo["bare"], repo["second"])
    assert r.passed is True
    assert "hello" in r.log
    assert r.duration >= 0


def test_command_fail(repo):
    r = CommandCI(py("import sys; print('boom'); sys.exit(3)")).run(repo["bare"], repo["second"])
    assert r.passed is False
    assert "boom" in r.log


def test_command_tests_the_given_commit(repo):
    ci = CommandCI(py("import pathlib, sys; sys.exit(0 if pathlib.Path('ok.txt').exists() else 1)"))
    assert ci.run(repo["bare"], repo["second"]).passed is True
    assert ci.run(repo["bare"], repo["first"]).passed is False


def test_command_stderr_in_log(repo):
    r = CommandCI(py("import sys; sys.stderr.write('to-stderr\\n')")).run(repo["bare"], repo["second"])
    assert "to-stderr" in r.log


def test_command_log_last_200_lines(repo):
    r = CommandCI(py("[print(f'line{i}') for i in range(500)]")).run(repo["bare"], repo["second"])
    lines = r.log.splitlines()
    assert len(lines) == 200
    assert lines[-1] == "line499"
    assert lines[0] == "line300"


def test_command_timeout(repo):
    r = CommandCI(py("import time; time.sleep(5)"), timeout=0.5).run(repo["bare"], repo["second"])
    assert r.passed is False
    assert "timed out" in r.log
    assert len(worktrees(repo["bare"])) == 1


def test_command_missing_program(repo):
    r = CommandCI("definitely-not-a-real-program-xyz --flag").run(repo["bare"], repo["second"])
    assert r.passed is False
    assert r.log
    assert len(worktrees(repo["bare"])) == 1


def test_command_no_shell(repo, tmp_path):
    marker = tmp_path / "shell-ran"
    r = CommandCI(f"echo hi ; touch {shlex.quote(str(marker))}").run(repo["bare"], repo["second"])
    assert not marker.exists()
    assert r.passed is True  # echo prints its arguments literally


def test_command_unknown_sha(repo):
    r = CommandCI(py("pass")).run(repo["bare"], "0" * 40)
    assert r.passed is False
    assert len(worktrees(repo["bare"])) == 1


def test_command_cleans_up(repo):
    CommandCI(py("pass")).run(repo["bare"], repo["second"])
    CommandCI(py("import sys; sys.exit(1)")).run(repo["bare"], repo["second"])
    assert len(worktrees(repo["bare"])) == 1


@pytest.mark.parametrize("args", [("",), ("   ",), (py("pass"), 0), (py("pass"), -1)])
def test_command_bad_config(args):
    with pytest.raises(ValueError):
        CommandCI(*args)
