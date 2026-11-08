import os
import subprocess

import pytest
from fastapi.testclient import TestClient

from agentcommit import mergequeue
from agentcommit.gitwrite import build_commit
from agentcommit.llmreview import FakeReviewer, LLMReview, LLMReviewError
from agentcommit.server import create_app
from agentcommit.store import open_store, save_session
from agentcommit.tokens import create_token

ENV_BASE = dict(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
SID = "session-auth"
ORIGIN = {"Origin": "http://testserver"}
XSS = '<script>alert("x")</script>'


def git(repo, *args):
    env = dict(os.environ)
    env.update(ENV_BASE, GIT_AUTHOR_NAME="S", GIT_AUTHOR_EMAIL="s@e.x",
               GIT_COMMITTER_NAME="S", GIT_COMMITTER_EMAIL="s@e.x")
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True, encoding="utf-8", env=env).stdout


def branch(bare, name, ops, message):
    sha = build_commit(bare, git(bare, "rev-parse", "main").strip(), ops, message, "A", "a@e.x")
    git(bare, "update-ref", f"refs/heads/{name}", sha)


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
    branch(bare, "agent/auth", [{"write": "src/auth/login.py", "content": XSS + "\n"}],
           f"Fix login\n\nSession-Id: {SID}\nTests: passed\n")
    branch(bare, "agent/billing", [{"write": "billing/pay.py", "content": "p\n"},
                                   {"write": "tests/test_pay.py", "content": "t\n"}], "Billing\n\nTests: passed\n")
    branch(bare, "agent/docs", [{"write": "README.md", "content": "hi\n"}], "Docs\n\nTests: passed\n")
    db = tmp_path / "data" / "server.db"
    conn = open_store(db)
    save_session(conn, SID, "transcript says <b>bold</b>\n")
    conn.close()
    reviewer = FakeReviewer(result=LLMReview("Summary <i>here</i>.", ["Mismatch <u>one</u>."], "claude-opus-5-5"))
    return {"root": root, "db": db, "reviewer": reviewer,
            "open": TestClient(create_app(root, db, reviewer=reviewer)),
            "auth": TestClient(create_app(root, db, reviewer=reviewer, require_auth=True))}


def token(env, actions, label=None):
    return create_token(env["db"], repo="myapp", branches=["agent/*"], paths=[], actions=actions, label=label)[1]


def login(env, s, client=None):
    c = client or env["auth"]
    r = c.post("/review/login", data={"token": s, "next": "/review/myapp"}, follow_redirects=False)
    assert r.status_code == 303, r.text
    return r


# --- inbox (auth off) ---

def test_inbox(env):
    r = env["open"].get("/review/myapp")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    html = r.text
    assert html.index("agent/auth") < html.index("agent/billing") < html.index("agent/docs")
    assert 'href="/review/myapp/agent/auth"' in html
    assert "touches sensitive path: src/auth/login.py" in html
    assert "0/2" in html          # billing needs two approvals
    assert "auto-approvable" in html


def test_inbox_shows_cached_summary_escaped(env):
    env["open"].post("/repos/myapp/reviews/agent/auth/summarize")
    html = env["open"].get("/review/myapp").text
    assert "Summary &lt;i&gt;here&lt;/i&gt;." in html
    assert "<i>here</i>" not in html


def test_unknown_repo_page(env):
    r = env["open"].get("/review/nope")
    assert r.status_code == 404
    assert r.headers["content-type"].startswith("text/html")


# --- detail ---

def test_detail_escapes_everything(env):
    env["open"].post("/repos/myapp/reviews/agent/auth/summarize")
    html = env["open"].get("/review/myapp/agent/auth").text
    assert "Fix login" in html
    assert "&lt;script&gt;" in html
    assert XSS not in html
    assert "Mismatch &lt;u&gt;one&lt;/u&gt;." in html
    assert "transcript says &lt;b&gt;bold&lt;/b&gt;" in html
    assert "<b>bold</b>" not in html
    assert 'action="/review/myapp/agent/auth/approve"' in html
    assert 'action="/review/myapp/agent/auth/summarize"' in html
    assert 'name="reviewer"' in html          # auth off: reviewer field


def test_detail_unknown_branch(env):
    assert env["open"].get("/review/myapp/agent/nope").status_code == 404


def test_detail_error_param_escaped(env):
    html = env["open"].get("/review/myapp/agent/auth", params={"error": "<b>bad</b>"}).text
    assert "&lt;b&gt;bad&lt;/b&gt;" in html


# --- forms (auth off) ---

def test_approve_form(env):
    r = env["open"].post("/review/myapp/agent/docs/approve", data={"reviewer": "alice"},
                         headers=ORIGIN, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/review/myapp/agent/docs"
    assert len(mergequeue.list_entries(env["db"], "myapp")) == 1
    assert "1/1" in env["open"].get("/review/myapp/agent/docs").text


def test_approve_form_needs_reviewer_when_auth_off(env):
    r = env["open"].post("/review/myapp/agent/docs/approve", data={}, headers=ORIGIN, follow_redirects=False)
    assert r.status_code == 400


@pytest.mark.parametrize("headers", [{}, {"Origin": "http://evil.example"}, {"Origin": "https://testserver"}])
def test_origin_check(env, headers):
    r = env["open"].post("/review/myapp/agent/docs/approve", data={"reviewer": "alice"},
                         headers=headers, follow_redirects=False)
    assert r.status_code == 403
    assert mergequeue.list_entries(env["db"], "myapp") == []


def test_summarize_form(env):
    r = env["open"].post("/review/myapp/agent/auth/summarize", data={}, headers=ORIGIN, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/review/myapp/agent/auth"
    assert len(env["reviewer"].calls) == 1
    env["open"].post("/review/myapp/agent/auth/summarize", data={"refresh": "1"}, headers=ORIGIN)
    assert len(env["reviewer"].calls) == 2


def test_summarize_form_error_redirects(env):
    client = TestClient(create_app(env["root"], env["db"], reviewer=FakeReviewer(error=LLMReviewError("down"))))
    r = client.post("/review/myapp/agent/auth/summarize", data={}, headers=ORIGIN, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"].startswith("/review/myapp/agent/auth?error=")
    assert "down" in client.get(r.headers["location"]).text


def test_summarize_form_no_reviewer(env):
    client = TestClient(create_app(env["root"], env["db"]))
    r = client.post("/review/myapp/agent/auth/summarize", data={}, headers=ORIGIN, follow_redirects=False)
    assert r.status_code == 303 and "error=" in r.headers["location"]


# --- login / logout / auth on ---

def test_not_signed_in_redirects(env):
    r = env["auth"].get("/review/myapp/agent/auth", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/review/login?next=/review/myapp/agent/auth" or \
        r.headers["location"] == "/review/login?next=%2Freview%2Fmyapp%2Fagent%2Fauth"


def test_login_page(env):
    r = env["auth"].get("/review/login")
    assert r.status_code == 200
    assert 'name="token"' in r.text and 'type="password"' in r.text


def test_login_bad_token(env):
    r = env["auth"].post("/review/login", data={"token": "ac_0123456789abcdef_nope"}, follow_redirects=False)
    assert r.status_code == 401
    assert "invalid or expired token" in r.text


def test_login_sets_cookie(env):
    r = login(env, token(env, ["read"]))
    assert r.headers["location"] == "/review/myapp"
    cookie = r.headers["set-cookie"]
    low = cookie.lower()
    assert cookie.startswith("agentcommit_token=")
    assert "httponly" in low and "samesite=strict" in low and "path=/review" in low
    assert "secure" not in low


def test_login_cookie_secure_over_https(env):
    client = TestClient(create_app(env["root"], env["db"], require_auth=True), base_url="https://testserver")
    r = login(env, token(env, ["read"]), client=client)
    assert "secure" in r.headers["set-cookie"].lower()


def test_login_rejects_open_redirect(env):
    s = token(env, ["read"])
    r = env["auth"].post("/review/login", data={"token": s, "next": "https://evil.example/"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/review/"


def test_signed_in_read_token(env):
    login(env, token(env, ["read"]))
    r = env["auth"].get("/review/myapp")
    assert r.status_code == 200 and "agent/auth" in r.text
    detail = env["auth"].get("/review/myapp/agent/auth").text
    assert "transcript says" not in detail
    r = env["auth"].post("/review/myapp/agent/docs/approve", data={}, headers=ORIGIN, follow_redirects=False)
    assert r.status_code == 403


def test_signed_in_review_token(env):
    login(env, token(env, ["read", "review"], label="Alice"))
    detail = env["auth"].get("/review/myapp/agent/auth").text
    assert "transcript says" in detail
    assert 'name="reviewer"' not in detail
    r = env["auth"].post("/review/myapp/agent/docs/approve", data={"reviewer": "mallory"},
                         headers=ORIGIN, follow_redirects=False)
    assert r.status_code == 303
    api = env["auth"].get("/review/myapp/agent/docs").text
    assert "Alice" in api and "mallory" not in api


def test_bearer_header_not_enough_for_pages(env):
    s = token(env, ["read"])
    r = env["auth"].get("/review/myapp", headers={"Authorization": f"Bearer {s}"}, follow_redirects=False)
    assert r.status_code == 303


def test_api_still_needs_bearer(env):
    login(env, token(env, ["read"]))
    assert env["auth"].get("/repos/myapp/reviews").status_code == 401


def test_logout(env):
    login(env, token(env, ["read"]))
    r = env["auth"].post("/review/logout", headers=ORIGIN, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/review/login"
    assert "agentcommit_token=" in r.headers["set-cookie"]
    assert env["auth"].get("/review/myapp", follow_redirects=False).status_code == 303


def test_logout_origin_check(env):
    login(env, token(env, ["read"]))
    assert env["auth"].post("/review/logout", follow_redirects=False).status_code == 403
