import asyncio
import os
import subprocess

import pytest
from fastapi.testclient import TestClient

from agentcommit import audit, gitwrite
from agentcommit.server import create_app
from agentcommit.upstream import UpstreamError, ensure_mirror

ENV_BASE = dict(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")


# --- ensure_mirror uses "--" ---

def test_option_looking_url_is_not_an_option(tmp_path):
    marker = tmp_path / "pwned"
    with pytest.raises(UpstreamError):
        ensure_mirror(tmp_path / "repos", "myapp", f"--upload-pack=touch {marker}")
    assert not marker.exists()
    assert not (tmp_path / "repos" / "myapp.git").exists()


def test_clone_args_use_double_dash(tmp_path, monkeypatch):
    seen = []
    real = subprocess.run

    def spy(args, *a, **k):
        if isinstance(args, (list, tuple)) and "clone" in args:
            seen.append(list(args))
        return real(args, *a, **k)

    monkeypatch.setattr(subprocess, "run", spy)
    w = tmp_path / "w"
    w.mkdir()
    env = {**os.environ, **ENV_BASE, "GIT_AUTHOR_NAME": "S", "GIT_AUTHOR_EMAIL": "s@e.x",
           "GIT_COMMITTER_NAME": "S", "GIT_COMMITTER_EMAIL": "s@e.x"}
    real(["git", "-C", str(w), "init", "-q", "-b", "main"], check=True, env=env)
    (w / "a").write_text("a")
    real(["git", "-C", str(w), "add", "."], check=True, env=env)
    real(["git", "-C", str(w), "commit", "-q", "-m", "s"], check=True, env=env)
    path = ensure_mirror(tmp_path / "repos", "myapp", str(w))
    assert path.is_dir()
    clone = [a for a in seen if "--bare" in a][0]
    i = clone.index("--")
    assert clone[i + 1] == str(w) and clone[i + 2] == str(path)


# --- audit runs off the event loop ---

@pytest.fixture
def app_env(tmp_path):
    w = tmp_path / "work"
    w.mkdir()
    env = {**os.environ, **ENV_BASE, "GIT_AUTHOR_NAME": "S", "GIT_AUTHOR_EMAIL": "s@e.x",
           "GIT_COMMITTER_NAME": "S", "GIT_COMMITTER_EMAIL": "s@e.x"}
    subprocess.run(["git", "-C", str(w), "init", "-q", "-b", "main"], check=True, env=env)
    (w / "README.md").write_text("hi\n")
    subprocess.run(["git", "-C", str(w), "add", "."], check=True, env=env)
    subprocess.run(["git", "-C", str(w), "commit", "-q", "-m", "s"], check=True, env=env)
    root = tmp_path / "repos"
    root.mkdir()
    subprocess.run(["git", "clone", "-q", "--bare", str(w), str(root / "myapp.git")], check=True, env=env)
    return root, tmp_path / "data" / "server.db"


def spy_record(monkeypatch):
    calls = []
    real = audit.record

    def record(*a, **k):
        try:
            asyncio.get_running_loop()
            on_loop = True
        except RuntimeError:
            on_loop = False
        calls.append({"on_loop": on_loop, "status": k.get("status")})
        return real(*a, **k)

    monkeypatch.setattr(audit, "record", record)
    return calls


def test_audit_write_off_event_loop(app_env, monkeypatch):
    calls = spy_record(monkeypatch)
    client = TestClient(create_app(*app_env, audit=True))
    assert client.get("/repos/myapp/tree").status_code == 200
    assert client.get("/repos/nope/tree").status_code == 404
    assert [c["status"] for c in calls] == [200, 404]
    assert all(c["on_loop"] is False for c in calls)


def test_audit_401_off_loop(app_env, monkeypatch):
    calls = spy_record(monkeypatch)
    client = TestClient(create_app(*app_env, audit=True, require_auth=True))
    assert client.get("/repos/myapp/tree").status_code == 401
    assert calls == [{"on_loop": False, "status": 401}]


def test_audit_500_path_off_loop(app_env, monkeypatch):
    calls = spy_record(monkeypatch)

    def boom(*a, **k):
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(gitwrite, "apply_change", boom)
    client = TestClient(create_app(*app_env, audit=True), raise_server_exceptions=False)
    main = subprocess.run(["git", "-C", str(app_env[0] / "myapp.git"), "rev-parse", "main"],
                          capture_output=True, text=True).stdout.strip()
    r = client.post("/repos/myapp/changes", json={
        "branch": "agent/x", "base": main, "ops": [{"write": "a", "content": "a"}],
        "message": "m", "provenance": {"model": "m", "session_id": "s"}})
    assert r.status_code == 500
    assert calls == [{"on_loop": False, "status": 500}]


def test_audit_failure_still_swallowed(app_env, monkeypatch):
    def broken(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(audit, "record", broken)
    client = TestClient(create_app(*app_env, audit=True))
    assert client.get("/repos/myapp/tree").status_code == 200
