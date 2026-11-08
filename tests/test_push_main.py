import os
import subprocess

import pytest

from agentcommit import cli, mergequeue, upstream
from agentcommit.ci import CIResult, FakeCI
from agentcommit.gitwrite import build_commit
from agentcommit.queuerunner import process_batch
from agentcommit.upstream import PushRejected, UpstreamError, ensure_mirror, has_origin, push_main

ENV_BASE = dict(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")


def git(repo, *args):
    env = dict(os.environ)
    env.update(ENV_BASE, GIT_AUTHOR_NAME="H", GIT_AUTHOR_EMAIL="h@e.x",
               GIT_COMMITTER_NAME="H", GIT_COMMITTER_EMAIL="h@e.x")
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True, encoding="utf-8", env=env).stdout


def tip(repo, ref="refs/heads/main"):
    return git(repo, "rev-parse", ref).strip()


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
    return {"github": github, "mirror": mirror, "root": root, "db": tmp_path / "data" / "server.db",
            "tmp": tmp_path}


def human_push(env, filename):
    """Someone pushes straight to GitHub's main."""
    sha = build_commit(env["github"], tip(env["github"]), [{"write": filename, "content": "h\n"}],
                       "human", "H", "h@e.x")
    git(env["github"], "update-ref", "refs/heads/main", sha)
    return sha


def queue(env, name):
    sha = build_commit(env["mirror"], tip(env["mirror"]), [{"write": f"{name}.txt", "content": name}],
                       name, "A", "a@e.x")
    git(env["mirror"], "update-ref", f"refs/heads/agent/{name}", sha)
    return mergequeue.enqueue(env["db"], repo="myapp", branch=f"agent/{name}", sha=sha)


def run(env, ci=None, **kw):
    return process_batch(env["mirror"], env["db"], "myapp", ci or FakeCI(), **kw)


# --- push_main / has_origin ---

def test_has_origin(env, tmp_path):
    assert has_origin(env["mirror"]) is True
    lonely = tmp_path / "lonely.git"
    subprocess.run(["git", "init", "-q", "--bare", str(lonely)], check=True)
    assert has_origin(lonely) is False


def test_push_main_fast_forward(env):
    new = build_commit(env["mirror"], tip(env["mirror"]), [{"write": "x", "content": "x"}], "m", "A", "a@e.x")
    push_main(env["mirror"], new)
    assert tip(env["github"]) == new


def test_push_main_rejected_when_github_moved(env):
    human_push(env, "human.txt")
    new = build_commit(env["mirror"], tip(env["mirror"]), [{"write": "x", "content": "x"}], "m", "A", "a@e.x")
    with pytest.raises(PushRejected):
        push_main(env["mirror"], new)
    assert isinstance(PushRejected("x"), UpstreamError)


@pytest.mark.parametrize("sha,branch", [("abc", "main"), ("A" * 40, "main"), ("a" * 40, "-x"), ("a" * 40, "")])
def test_push_main_validation(env, sha, branch):
    with pytest.raises(ValueError):
        push_main(env["mirror"], sha, branch)


def test_never_forces(env, monkeypatch):
    seen = []
    real = subprocess.run

    def spy(args, *a, **k):
        if isinstance(args, (list, tuple)) and "push" in args:
            seen.append(list(args))
        return real(args, *a, **k)

    monkeypatch.setattr(subprocess, "run", spy)
    human_push(env, "human.txt")
    queue(env, "a")
    run(env, push_main=True)                       # fetch picks up human commit -> push succeeds
    queue(env, "b")
    run(env, push_main=True)
    assert seen, "expected at least one push"
    for args in seen:
        assert not any(a in ("--force", "-f") or a.startswith("--force") for a in args)
        assert not any(a.startswith("+") for a in args)


# --- process_batch with push_main ---

def test_success_moves_github_and_local(env):
    a = queue(env, "a")
    s = run(env, push_main=True)
    assert s["pushed"] is True and s["push_error"] is None
    assert s["merged"] == [a.id]
    assert tip(env["github"]) == tip(env["mirror"]) == s["main"]
    assert mergequeue.get(env["db"], a.id).status == "merged"


def test_fetch_first_builds_on_latest_github(env):
    human = human_push(env, "human.txt")
    a = queue(env, "a")                             # branch made before the mirror saw the human commit
    s = run(env, push_main=True)
    assert s["pushed"] is True and s["merged"] == [a.id]
    assert git(env["github"], "merge-base", "--is-ancestor", human, "refs/heads/main") == ""
    assert git(env["github"], "show", "refs/heads/main:human.txt") == "h\n"
    assert git(env["github"], "show", "refs/heads/main:a.txt") == "a"


class MovingGithubCI(FakeCI):
    """While CI runs, a human pushes to GitHub's main."""

    def __init__(self, env):
        super().__init__()
        self.env = env

    def run(self, repo, sha, *, changes=()):
        if not self.runs:
            human_push(self.env, "late.txt")
        return super().run(repo, sha, changes=changes)


def test_github_moved_during_batch(env):
    a = queue(env, "a")
    local_before = tip(env["mirror"])
    s = run(env, ci=MovingGithubCI(env), push_main=True)
    assert s["pushed"] is False and s["push_error"]
    assert s["main"] is None and s["merged"] == [] and s["requeued"] == [a.id]
    assert tip(env["mirror"]) == local_before
    assert git(env["github"], "show", "refs/heads/main:late.txt") == "h\n"
    assert mergequeue.get(env["db"], a.id).status == "queued"


def test_rejected_entries_stay_rejected(env):
    good = queue(env, "good")
    bad = queue(env, "bad")
    s = run(env, ci=FakeCI(fails=lambda ch: bad.id in ch), push_main=True)
    assert s["pushed"] is True and s["rejected"] == [bad.id] and s["merged"] == [good.id]
    assert git(env["github"], "ls-tree", "--name-only", "refs/heads/main").split() == ["README.md", "good.txt"]


def test_all_bad_no_push(env):
    queue(env, "bad")
    before = tip(env["github"])
    s = run(env, ci=FakeCI(fails=lambda ch: bool(ch)), push_main=True)
    assert s["pushed"] is False and s["push_error"] is None
    assert tip(env["github"]) == before


def test_no_origin_raises_before_taking_batch(env, tmp_path):
    lonely_root = tmp_path / "lonely"
    lonely_root.mkdir()
    lonely = lonely_root / "myapp.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(env["github"]), str(lonely)], check=True)
    git(lonely, "remote", "remove", "origin")
    sha = build_commit(lonely, tip(lonely), [{"write": "x", "content": "x"}], "m", "A", "a@e.x")
    git(lonely, "update-ref", "refs/heads/agent/x", sha)
    e = mergequeue.enqueue(env["db"], repo="myapp", branch="agent/x", sha=sha)
    with pytest.raises(UpstreamError):
        process_batch(lonely, env["db"], "myapp", FakeCI(), push_main=True)
    assert mergequeue.get(env["db"], e.id).status == "queued"


def test_flag_off_unchanged(env):
    a = queue(env, "a")
    before = tip(env["github"])
    s = run(env)
    assert "pushed" not in s and "push_error" not in s
    assert s["merged"] == [a.id]
    assert tip(env["github"]) == before
    assert tip(env["mirror"]) == s["main"]


# --- CLI ---

def ok_ci():
    return "true"


def cli_run(capsys, env, *extra):
    code = cli.main(["queue", "run", "--repos-root", str(env["root"]), "--db", str(env["db"]),
                     "--repo", "myapp", "--ci-command", ok_ci(), *extra])
    out, err = capsys.readouterr()
    return code, out, err


def test_cli_push_main(capsys, env):
    queue(env, "a")
    code, out, err = cli_run(capsys, env, "--push-main")
    assert code == 0, err
    assert "pushed=yes" in out
    assert tip(env["github"]) == tip(env["mirror"])


def test_cli_without_flag(capsys, env):
    queue(env, "a")
    before = tip(env["github"])
    code, out, _ = cli_run(capsys, env)
    assert code == 0 and "pushed=" not in out
    assert tip(env["github"]) == before


def test_cli_push_main_without_origin(capsys, env):
    git(env["mirror"], "remote", "remove", "origin")
    code, out, err = cli_run(capsys, env, "--push-main")
    assert code == 1 and out == ""
    assert err.startswith("agentcommit: ") and "origin" in err
