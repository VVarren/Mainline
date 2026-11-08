import os
import subprocess

import pytest

from agentcommit.lazyfs import Attr, LazyTree
from agentcommit.objcache import ObjectCache
from agentcommit.objclient import LocalSource, ObjectStore

ENV_BASE = dict(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")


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
    (w / "README.md").write_text("hello world\n")
    (w / "src" / "pkg").mkdir(parents=True)
    (w / "src" / "pkg" / "mod.py").write_text("x = 1\n")
    (w / "src" / "other.py").write_text("o\n")
    (w / "run.sh").write_text("#!/bin/sh\necho hi\n")
    os.chmod(w / "run.sh", 0o755)
    os.symlink("README.md", w / "link")
    git(w, "add", ".")
    git(w, "update-index", "--add", "--cacheinfo", "160000,1111111111111111111111111111111111111111,vendor")
    git(w, "commit", "-q", "-m", "seed")
    first = git(w, "rev-parse", "HEAD").strip()
    (w / "README.md").write_text("changed\n")
    git(w, "add", "README.md")             # not "commit -a": that drops the unpopulated gitlink
    git(w, "commit", "-q", "-m", "second")
    bare = tmp_path / "repo.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(w), str(bare)], check=True,
                   env={**os.environ, **ENV_BASE})
    store = ObjectStore(LocalSource(bare), ObjectCache(tmp_path / "cache"))
    return {"bare": bare, "store": store, "first": first}


def tree(env, rev="main"):
    return LazyTree(env["store"], rev)


def test_root(env):
    t = tree(env)
    assert t.stat("") == Attr("dir", 0, 0o040000, False)
    assert t.stat("/") == t.stat("")
    assert t.listdir("") == ["README.md", "link", "run.sh", "src", "vendor"]


def test_stat_kinds(env):
    t = tree(env)
    assert t.stat("README.md") == Attr("file", len("changed\n"), 0o100644, False)
    assert t.stat("run.sh") == Attr("file", len("#!/bin/sh\necho hi\n"), 0o100755, True)
    assert t.stat("src") == Attr("dir", 0, 0o040000, False)
    assert t.stat("link") == Attr("symlink", len("README.md"), 0o120000, False)
    assert t.stat("vendor") == Attr("submodule", 0, 0o160000, False)


def test_listdir_nested(env):
    t = tree(env)
    assert t.listdir("src") == ["other.py", "pkg"]
    assert t.listdir("/src/pkg/") == ["mod.py"]
    assert t.listdir("vendor") == []


def test_read(env):
    t = tree(env)
    assert t.read("README.md") == b"changed\n"
    assert t.read("src/pkg/mod.py") == b"x = 1\n"
    assert t.read("README.md", size=3) == b"cha"
    assert t.read("README.md", size=3, offset=2) == b"ang"
    assert t.read("README.md", offset=100) == b""
    assert t.read("link") == b"README.md"


def test_readlink(env):
    t = tree(env)
    assert t.readlink("link") == "README.md"
    with pytest.raises(ValueError):
        t.readlink("README.md")


def test_fixed_commit(env):
    old = tree(env, env["first"])
    assert old.read("README.md") == b"hello world\n"
    assert old.commit == env["first"]


def test_errors(env):
    t = tree(env)
    with pytest.raises(FileNotFoundError):
        t.stat("nope")
    with pytest.raises(FileNotFoundError):
        t.read("src/nope.py")
    with pytest.raises(NotADirectoryError):
        t.listdir("README.md")
    with pytest.raises(NotADirectoryError):
        t.stat("README.md/x")
    with pytest.raises(IsADirectoryError):
        t.read("src")
    with pytest.raises(IsADirectoryError):
        t.read("vendor")
    for bad in ["../x", "a//b", "src/./pkg", "src/../README.md"]:
        with pytest.raises(ValueError):
            t.stat(bad)


# --- laziness: count what was fetched ---

def test_fetch_counts(env):
    s = env["store"]
    t = LazyTree(s, "main")
    assert s.fetched_objects == 1                 # the commit
    t.listdir("")
    assert s.fetched_objects == 2                 # + root tree
    t.stat("README.md")
    assert s.fetched_objects == 2                 # size from the root tree, no blob
    t.read("src/pkg/mod.py")
    assert s.fetched_objects == 5                 # + src tree, pkg tree, one blob
    assert s.fetched_bytes == len(b"x = 1\n")
    t.read("src/pkg/mod.py")
    t.listdir("src")
    assert s.fetched_objects == 5                 # all cached


def test_commit_resolved_once(env):
    s = env["store"]
    t = LazyTree(s, "main")
    for _ in range(3):
        t.listdir("")
    assert s.fetched_objects == 2
