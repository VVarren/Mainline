import os
import subprocess

import httpx
import pytest
from fastapi.testclient import TestClient

from agentcommit.objcache import ObjectCache, TreeEntry, blob_sha
from agentcommit.objclient import HttpSource, LocalSource, ObjectStore
from agentcommit.server import create_app
from agentcommit.tokens import create_token

ENV_BASE = dict(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
BINARY = bytes(range(256))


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
    (w / "src").mkdir()
    (w / "src" / "app.py").write_text("x = 1\n")
    (w / "data.bin").write_bytes(BINARY)
    git(w, "add", ".")
    git(w, "commit", "-q", "-m", "seed")
    git(w, "branch", "agent/x")
    root = tmp_path / "repos"
    root.mkdir()
    bare = root / "myapp.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(w), str(bare)], check=True,
                   env={**os.environ, **ENV_BASE})
    db = tmp_path / "data" / "server.db"
    return {"bare": bare, "root": root, "db": db, "tmp": tmp_path,
            "commit": git(bare, "rev-parse", "main").strip(),
            "tree": git(bare, "rev-parse", "main^{tree}").strip(),
            "readme": git(bare, "rev-parse", "main:README.md").strip(),
            "bin": git(bare, "rev-parse", "main:data.bin").strip(),
            "client": TestClient(create_app(root, db))}


def http(env, **kw):
    return HttpSource("http://testserver", "myapp", client=kw.pop("client", env["client"]), **kw)


def local(env):
    return LocalSource(env["bare"])


# --- sources agree ---

@pytest.mark.parametrize("make", [http, local])
def test_commit(env, make):
    src = make(env)
    assert src.commit("main") == (env["commit"], env["tree"])
    assert src.commit("agent/x") == (env["commit"], env["tree"])
    assert src.commit(env["commit"]) == (env["commit"], env["tree"])


@pytest.mark.parametrize("make", [http, local])
def test_tree(env, make):
    entries = make(env).tree(env["tree"])
    assert all(isinstance(e, TreeEntry) for e in entries)
    by = {e.name: e for e in entries}
    assert by["README.md"] == TreeEntry("README.md", "100644", "blob", env["readme"], 6)
    assert by["src"].type == "tree" and by["src"].size is None and by["src"].mode == "040000"


def test_sources_agree(env):
    assert http(env).tree(env["tree"]) == local(env).tree(env["tree"])


@pytest.mark.parametrize("make", [http, local])
def test_blob(env, make):
    src = make(env)
    assert src.blob(env["readme"]) == b"hello\n"
    assert src.blob(env["bin"]) == BINARY


@pytest.mark.parametrize("make", [http, local])
def test_missing(env, make):
    src = make(env)
    with pytest.raises(KeyError):
        src.commit("nope")
    with pytest.raises(KeyError):
        src.tree("0" * 40)
    with pytest.raises(KeyError):
        src.blob(env["tree"])          # wrong type
    with pytest.raises(KeyError):
        src.tree(env["readme"])


def test_local_rejects_option_like_rev(env):
    with pytest.raises(KeyError):
        local(env).commit("--all")


# --- http details ---

def test_http_sends_token(env):
    client = TestClient(create_app(env["root"], env["db"], require_auth=True))
    _, s = create_token(env["db"], repo="myapp", branches=["agent/*"], paths=[], actions=["read"])
    src = http(env, client=client, token=s)
    assert src.commit("main")[0] == env["commit"]
    assert src.blob(env["readme"]) == b"hello\n"


def test_http_permission_errors(env):
    client = TestClient(create_app(env["root"], env["db"], require_auth=True))
    with pytest.raises(PermissionError):
        http(env, client=client).commit("main")
    _, s = create_token(env["db"], repo="myapp", branches=["agent/*"], paths=["src"], actions=["read"])
    with pytest.raises(PermissionError):
        http(env, client=client, token=s).tree(env["tree"])


def test_http_other_errors(env):
    def handler(request):
        return httpx.Response(500, text="boom")

    client = httpx.Client(base_url="http://x", transport=httpx.MockTransport(handler))
    with pytest.raises(RuntimeError):
        HttpSource("http://x", "myapp", client=client).blob("a" * 40)


def test_http_quotes_rev(env):
    seen = []

    def handler(request):
        seen.append(request.url.raw_path.decode())
        return httpx.Response(200, json={"sha": "a" * 40, "tree": "b" * 40})

    client = httpx.Client(base_url="http://x", transport=httpx.MockTransport(handler))
    HttpSource("http://x", "myapp", client=client).commit("agent/a b")
    assert seen == ["/repos/myapp/commits/agent/a%20b"]


def test_http_default_client():
    src = HttpSource("http://example.invalid", "myapp")
    assert isinstance(src.client, httpx.Client)


# --- ObjectStore ---

def store(env, src, cache_dir="cache"):
    return ObjectStore(src, ObjectCache(env["tmp"] / cache_dir))


def test_store_reads_and_counts(env):
    s = store(env, local(env))
    assert s.commit("main") == (env["commit"], env["tree"])
    assert s.tree(env["tree"]) == local(env).tree(env["tree"])
    assert s.blob(env["bin"]) == BINARY
    assert s.fetched_objects == 3
    assert s.fetched_bytes == len(BINARY)
    # cached now
    s.tree(env["tree"])
    s.blob(env["bin"])
    assert s.fetched_objects == 3


def test_commit_by_sha_cached_but_names_not(env):
    s = store(env, local(env))
    s.commit("main")
    s.commit(env["commit"])           # by sha: cached from the first call
    assert s.fetched_objects == 1
    s.commit("main")                  # by name: always asks
    assert s.fetched_objects == 2


def test_second_store_uses_cache(env):
    first = store(env, http(env))
    first.commit("main")
    first.tree(env["tree"])
    first.blob(env["readme"])
    second = store(env, http(env))
    second.commit(env["commit"])
    second.tree(env["tree"])
    second.blob(env["readme"])
    assert second.fetched_objects == 0 and second.fetched_bytes == 0


def test_store_rejects_bad_data(env):
    class Liar:
        def commit(self, rev):
            return ("a" * 40, "b" * 40)

        def tree(self, sha):
            return []

        def blob(self, sha):
            return b"not what you asked for"

    s = store(env, Liar())
    with pytest.raises(ValueError):
        s.blob(env["readme"])
    with pytest.raises(ValueError):
        s.tree(env["tree"])


def test_store_missing_propagates(env):
    with pytest.raises(KeyError):
        store(env, local(env)).blob("0" * 40)


def test_store_with_layered_cache(env):
    from agentcommit.objcache import LayeredCache
    shared = ObjectCache(env["tmp"] / "shared")
    shared.put_blob(env["readme"], b"hello\n")
    s = ObjectStore(local(env), LayeredCache(ObjectCache(env["tmp"] / "local"), shared))
    assert s.blob(env["readme"]) == b"hello\n"
    assert s.fetched_objects == 0
