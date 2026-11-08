import os
import subprocess
import shutil

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agentcommit import cli, upstream
from agentcommit.server import create_app
from agentcommit.upstream import UpstreamError, ensure_mirror, fetch, push_branch

SID = "11111111-2222-3333-4444-555555555555"
ENV_BASE = dict(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")


def git(repo, *args):
    env = dict(os.environ)
    env.update(ENV_BASE, GIT_AUTHOR_NAME="Human", GIT_AUTHOR_EMAIL="h@e.x",
               GIT_COMMITTER_NAME="Human", GIT_COMMITTER_EMAIL="h@e.x")
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True, encoding="utf-8", env=env).stdout


def rev(repo, ref):
    r = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", ref],
                       capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else None


@pytest.fixture
def gh(tmp_path):
    """A local bare repo standing in for GitHub, plus a human's clone of it."""
    origin = tmp_path / "github" / "myapp.git"
    origin.parent.mkdir()
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True,
                   env={**os.environ, **ENV_BASE})
    human = tmp_path / "human"
    subprocess.run(["git", "clone", "-q", str(origin), str(human)], check=True,
                   capture_output=True, env={**os.environ, **ENV_BASE})
    git(human, "symbolic-ref", "HEAD", "refs/heads/main")
    (human / "README.md").write_text("hello\n")
    git(human, "add", ".")
    git(human, "commit", "-q", "-m", "seed")
    git(human, "push", "-q", "origin", "main")
    root = tmp_path / "repos"
    root.mkdir()
    return {"origin": origin, "human": human, "root": root, "tmp": tmp_path}


def human_commit(gh, filename, content, branch="main"):
    (gh["human"] / filename).write_text(content)
    git(gh["human"], "add", filename)
    git(gh["human"], "commit", "-q", "-m", f"human {filename}")
    git(gh["human"], "push", "-q", "origin", branch)
    return git(gh["human"], "rev-parse", "HEAD").strip()


def body(base, **over):
    b = {"branch": "agent/fix", "base": base,
         "ops": [{"write": "agent.txt", "content": "a\n"}],
         "message": "Agent change", "provenance": {"model": "claude-opus-5-5", "session_id": SID}}
    b.update(over)
    return b


# --- ensure_mirror ---

def test_ensure_mirror_clones(gh):
    path = ensure_mirror(gh["root"], "myapp", str(gh["origin"]))
    assert path == gh["root"] / "myapp.git"
    assert rev(path, "refs/heads/main") == rev(gh["origin"], "refs/heads/main")
    assert git(path, "remote", "get-url", "origin").strip() == str(gh["origin"])


def test_ensure_mirror_existing_untouched(gh):
    path = ensure_mirror(gh["root"], "myapp", str(gh["origin"]))
    marker = path / "marker"
    marker.write_text("x")
    again = ensure_mirror(gh["root"], "myapp", "/somewhere/else.git")
    assert again == path
    assert marker.exists()
    assert git(path, "remote", "get-url", "origin").strip() == str(gh["origin"])


@pytest.mark.parametrize("name", ["", "../x", ".hidden", "a/b"])
def test_ensure_mirror_bad_name(gh, name):
    with pytest.raises(ValueError):
        ensure_mirror(gh["root"], name, str(gh["origin"]))


def test_ensure_mirror_bad_url(gh):
    with pytest.raises(UpstreamError):
        ensure_mirror(gh["root"], "myapp", str(gh["tmp"] / "nope.git"))
    assert not (gh["root"] / "myapp.git").exists()


# --- fetch ---

def test_fetch_updates_main(gh):
    mirror = ensure_mirror(gh["root"], "myapp", str(gh["origin"]))
    new = human_commit(gh, "h.txt", "h\n")
    assert rev(mirror, "refs/heads/main") != new
    fetch(mirror)
    assert rev(mirror, "refs/heads/main") == new


def test_fetch_never_overwrites_agent_branches(gh):
    mirror = ensure_mirror(gh["root"], "myapp", str(gh["origin"]))
    local_tip = rev(mirror, "refs/heads/main")
    git(mirror, "update-ref", "refs/heads/agent/fix", local_tip)
    # someone pushes a different agent/fix upstream
    git(gh["human"], "checkout", "-q", "-b", "agent/fix")
    human_commit(gh, "x.txt", "x\n", branch="agent/fix")
    fetch(mirror)
    assert rev(mirror, "refs/heads/agent/fix") == local_tip


def test_fetch_failure(gh):
    mirror = ensure_mirror(gh["root"], "myapp", str(gh["origin"]))
    shutil.rmtree(gh["origin"])
    with pytest.raises(UpstreamError):
        fetch(mirror)


# --- push_branch ---

def test_push_branch(gh):
    mirror = ensure_mirror(gh["root"], "myapp", str(gh["origin"]))
    git(mirror, "update-ref", "refs/heads/agent/x", rev(mirror, "refs/heads/main"))
    push_branch(mirror, "agent/x")
    assert rev(gh["origin"], "refs/heads/agent/x") == rev(mirror, "refs/heads/main")


@pytest.mark.parametrize("branch", ["main", "agent/", "feature/x", "agents/x"])
def test_push_refuses_non_agent(gh, branch):
    mirror = ensure_mirror(gh["root"], "myapp", str(gh["origin"]))
    with pytest.raises(ValueError):
        push_branch(mirror, branch)


def test_push_failure(gh):
    mirror = ensure_mirror(gh["root"], "myapp", str(gh["origin"]))
    git(mirror, "update-ref", "refs/heads/agent/x", rev(mirror, "refs/heads/main"))
    shutil.rmtree(gh["origin"])
    with pytest.raises(UpstreamError):
        push_branch(mirror, "agent/x")


# --- server with upstream ---

@pytest.fixture
def served(gh):
    mirror = ensure_mirror(gh["root"], "myapp", str(gh["origin"]))
    client = TestClient(create_app(gh["root"], gh["tmp"] / "p.db", upstream=True))
    return {**gh, "mirror": mirror, "client": client}


def test_commit_is_pushed_upstream(served):
    base = rev(served["mirror"], "refs/heads/main")
    r = served["client"].post("/repos/myapp/changes", json=body(base))
    assert r.status_code == 201, r.text
    data = r.json()
    assert data["pushed"] is True
    assert "push_error" not in data
    assert rev(served["origin"], "refs/heads/agent/fix") == data["sha"]
    sid = git(served["origin"], "log", "-1", "--format=%(trailers:key=Session-Id,valueonly)",
              "refs/heads/agent/fix").strip()
    assert sid == SID
    assert rev(served["origin"], "refs/heads/main") == base  # main never pushed


def test_fetch_before_commit_allows_new_upstream_base(served):
    new_main = human_commit(served, "h.txt", "h\n")
    assert rev(served["mirror"], new_main + "^{commit}") is None  # mirror hasn't seen it
    r = served["client"].post("/repos/myapp/changes", json=body(new_main))
    assert r.status_code == 201, r.text
    assert rev(served["mirror"], "refs/heads/main") == new_main
    assert git(served["origin"], "show", "refs/heads/agent/fix:h.txt") == "h\n"


def test_stale_upstream_main_still_lands(served):
    old = rev(served["mirror"], "refs/heads/main")
    first = served["client"].post("/repos/myapp/changes", json=body(old)).json()["sha"]
    human_commit(served, "h.txt", "h\n")
    r = served["client"].post("/repos/myapp/changes",
                              json=body(old, ops=[{"write": "two.txt", "content": "2\n"}]))
    assert r.status_code == 201, r.text
    assert r.json()["status"] == "merged"
    assert git(served["origin"], "log", "-1", "--format=%P", "refs/heads/agent/fix").split()[0] == first


def test_push_failure_still_201(served):
    base = rev(served["mirror"], "refs/heads/main")
    shutil.rmtree(served["origin"])
    r = served["client"].post("/repos/myapp/changes", json=body(base))
    assert r.status_code == 201, r.text
    data = r.json()
    assert data["pushed"] is False
    assert data["push_error"]
    assert rev(served["mirror"], "refs/heads/agent/fix") == data["sha"]


def test_conflict_not_pushed(served):
    base = rev(served["mirror"], "refs/heads/main")
    served["client"].post("/repos/myapp/changes",
                          json=body(base, ops=[{"write": "README.md", "content": "A\n"}]))
    pushed_tip = rev(served["origin"], "refs/heads/agent/fix")
    r = served["client"].post("/repos/myapp/changes",
                              json=body(base, ops=[{"write": "README.md", "content": "B\n"}]))
    assert r.status_code == 409
    assert "pushed" not in r.json()
    assert rev(served["origin"], "refs/heads/agent/fix") == pushed_tip


def test_no_upstream_mode_has_no_pushed_key(gh):
    mirror = ensure_mirror(gh["root"], "myapp", str(gh["origin"]))
    client = TestClient(create_app(gh["root"], gh["tmp"] / "p.db"))
    r = client.post("/repos/myapp/changes", json=body(rev(mirror, "refs/heads/main")))
    assert r.status_code == 201
    assert "pushed" not in r.json()
    assert rev(gh["origin"], "refs/heads/agent/fix") is None


# --- agentcommit serve ---

def test_serve_help():
    with pytest.raises(SystemExit) as exc:
        cli.main(["serve", "--help"])
    assert exc.value.code == 0


def test_serve_mirrors_and_runs(gh, monkeypatch):
    import uvicorn
    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: calls.append((app, kw)))
    code = cli.main(["serve", "--repos-root", str(gh["root"]), "--db", str(gh["tmp"] / "p.db"),
                     "--repo", f"myapp={gh['origin']}"])
    assert code == 0
    assert (gh["root"] / "myapp.git").is_dir()
    assert len(calls) == 1
    app, kw = calls[0]
    assert isinstance(app, FastAPI)
    assert kw.get("host") == "127.0.0.1"
    assert kw.get("port") == 8000


def test_serve_custom_host_port(gh, monkeypatch):
    import uvicorn
    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: calls.append(kw))
    cli.main(["serve", "--repos-root", str(gh["root"]), "--db", str(gh["tmp"] / "p.db"),
              "--host", "0.0.0.0", "--port", "9001"])
    assert calls == [{"host": "0.0.0.0", "port": 9001}]


def test_serve_bad_repo_value(gh, monkeypatch, capsys):
    import uvicorn
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: pytest.fail("should not run"))
    code = cli.main(["serve", "--repos-root", str(gh["root"]), "--db", str(gh["tmp"] / "p.db"),
                     "--repo", "no-equals-sign"])
    assert code == 1
    assert capsys.readouterr().err.startswith("agentcommit: ")
