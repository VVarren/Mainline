import os
import re
import subprocess

import pytest
from fastapi.testclient import TestClient

from agentcommit.gitwrite import build_commit
from agentcommit.llmreview import FakeReviewer, LLMReview
from agentcommit.server import create_app

ENV_BASE = dict(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
ORIGIN = {"Origin": "http://testserver"}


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
    (w / "README.md").write_text("hello\n")
    git(w, "add", ".")
    git(w, "commit", "-q", "-m", "seed")
    root = tmp_path / "repos"
    root.mkdir()
    bare = root / "myapp.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(w), str(bare)], check=True,
                   env={**os.environ, **ENV_BASE})
    sha = build_commit(bare, git(bare, "rev-parse", "main").strip(),
                       [{"write": "a.py", "content": "a\n"}], "Add a", "A", "a@e.x")
    git(bare, "update-ref", "refs/heads/agent/a", sha)
    reviewer = FakeReviewer(result=LLMReview("A summary.", [], "claude-opus-5-5"))
    client = TestClient(create_app(root, tmp_path / "data" / "server.db", reviewer=reviewer))
    return {"client": client, "reviewer": reviewer}


def summarize_form(html):
    m = re.search(r'<form[^>]*action="/review/myapp/agent/a/summarize"[^>]*>(.*?)</form>', html, re.S)
    assert m, "summarize form not found"
    return m.group(0)


def test_button_before_summary(env):
    form = summarize_form(env["client"].get("/review/myapp/agent/a").text)
    assert ">Summarize</button>" in form
    assert 'name="refresh"' not in form
    assert "Refresh summary" not in form
    assert 'method="post"' in form.lower()


def test_button_after_summary(env):
    env["client"].post("/review/myapp/agent/a/summarize", data={}, headers=ORIGIN)
    form = summarize_form(env["client"].get("/review/myapp/agent/a").text)
    assert ">Refresh summary</button>" in form
    assert 'name="refresh"' in form and 'value="1"' in form
    assert ">Summarize</button>" not in form


def test_clicking_summarize_twice_calls_once(env):
    for _ in range(2):
        r = env["client"].post("/review/myapp/agent/a/summarize", data={}, headers=ORIGIN, follow_redirects=False)
        assert r.status_code == 303
    assert len(env["reviewer"].calls) == 1


def test_refresh_calls_again(env):
    env["client"].post("/review/myapp/agent/a/summarize", data={}, headers=ORIGIN)
    env["client"].post("/review/myapp/agent/a/summarize", data={"refresh": "1"}, headers=ORIGIN)
    assert len(env["reviewer"].calls) == 2
