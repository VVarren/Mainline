import hashlib
import os
import subprocess
import threading

import pytest

from agentcommit.objcache import LayeredCache, ObjectCache, TreeEntry, blob_sha, tree_sha

ENV_BASE = dict(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
T1 = "a" * 40


def git(repo, *args, input=None):
    env = dict(os.environ)
    env.update(ENV_BASE, GIT_AUTHOR_NAME="S", GIT_AUTHOR_EMAIL="s@e.x",
               GIT_COMMITTER_NAME="S", GIT_COMMITTER_EMAIL="s@e.x")
    return subprocess.run(["git", "-C", str(repo), *args], check=True, input=input,
                          capture_output=True, env=env).stdout


@pytest.fixture
def repo(tmp_path):
    w = tmp_path / "work"
    w.mkdir()
    git(w, "init", "-q", "-b", "main")
    (w / "README.md").write_text("hello\n")
    (w / "a.b").write_text("ab\n")
    (w / "a").mkdir()
    (w / "a" / "x.py").write_text("x\n")
    (w / "a-b").write_text("dash\n")
    (w / "run.sh").write_text("#!/bin/sh\n")
    os.chmod(w / "run.sh", 0o755)
    (w / "é.txt").write_text("u\n", encoding="utf-8")
    os.symlink("README.md", w / "link")
    git(w, "add", ".")
    git(w, "update-index", "--add", "--cacheinfo", "160000,1111111111111111111111111111111111111111,vendor")
    git(w, "commit", "-q", "-m", "seed")
    return w


def ls_tree(repo, rev="HEAD"):
    out = git(repo, "ls-tree", "-l", "-z", rev).decode("utf-8")
    entries = []
    for rec in out.split("\0"):
        if not rec:
            continue
        meta, name = rec.split("\t", 1)
        mode, typ, sha, size = meta.split()
        entries.append(TreeEntry(name, mode, typ, sha, None if size == "-" else int(size)))
    return entries


@pytest.fixture
def cache(tmp_path):
    return ObjectCache(tmp_path / "cache")


# --- hashes ---

def test_blob_sha_matches_git(repo):
    for data in [b"", b"hello\n", bytes(range(256))]:
        assert blob_sha(data) == git(repo, "hash-object", "--stdin", input=data).decode().strip()


def test_tree_sha_matches_git(repo):
    entries = ls_tree(repo)
    assert tree_sha(entries) == git(repo, "rev-parse", "HEAD^{tree}").decode().strip()


def test_tree_sha_order_independent(repo):
    entries = ls_tree(repo)
    assert tree_sha(list(reversed(entries))) == tree_sha(entries)


def test_tree_sha_ignores_sizes(repo):
    entries = [TreeEntry(e.name, e.mode, e.type, e.sha, None) for e in ls_tree(repo)]
    assert tree_sha(entries) == git(repo, "rev-parse", "HEAD^{tree}").decode().strip()


def test_git_order_dir_vs_file(repo):
    # "a" (dir) sorts as "a/", after "a-b" and "a.b"
    names = [e.name for e in ls_tree(repo)]
    assert names.index("a-b") < names.index("a.b") < names.index("a")


# --- blobs ---

def test_blob_round_trip(cache):
    data = b"hello\n"
    sha = blob_sha(data)
    assert cache.get_blob(sha) is None
    cache.put_blob(sha, data)
    assert cache.get_blob(sha) == data


def test_blob_file_layout(tmp_path):
    c = ObjectCache(tmp_path / "c")
    data = b"x"
    sha = blob_sha(data)
    c.put_blob(sha, data)
    assert (tmp_path / "c" / "blob" / sha[:2] / sha[2:]).read_bytes() == data


def test_blob_hash_mismatch(cache, tmp_path):
    with pytest.raises(ValueError):
        cache.put_blob(blob_sha(b"one"), b"two")
    assert cache.get_blob(blob_sha(b"one")) is None


def test_corrupt_blob_is_miss_and_removed(tmp_path):
    c = ObjectCache(tmp_path / "c")
    data = b"good"
    sha = blob_sha(data)
    c.put_blob(sha, data)
    path = tmp_path / "c" / "blob" / sha[:2] / sha[2:]
    path.write_bytes(b"evil")
    assert c.get_blob(sha) is None
    assert not path.exists()


@pytest.mark.parametrize("bad", ["abc", "A" * 40, "g" * 40, "", None])
def test_bad_sha(cache, bad):
    with pytest.raises(ValueError):
        cache.get_blob(bad)
    with pytest.raises(ValueError):
        cache.put_blob(bad, b"x")


# --- trees ---

def test_tree_round_trip(cache, repo):
    entries = ls_tree(repo)
    sha = tree_sha(entries)
    cache.put_tree(sha, list(reversed(entries)))
    got = cache.get_tree(sha)
    assert got == entries                       # git order, sizes kept
    assert all(isinstance(e, TreeEntry) for e in got)


def test_tree_hash_mismatch(cache, repo):
    entries = ls_tree(repo)
    with pytest.raises(ValueError):
        cache.put_tree(T1, entries)


def test_corrupt_tree(tmp_path, repo):
    c = ObjectCache(tmp_path / "c")
    entries = ls_tree(repo)
    sha = tree_sha(entries)
    c.put_tree(sha, entries)
    path = tmp_path / "c" / "tree" / sha[:2] / sha[2:]
    path.write_text("not json")
    assert c.get_tree(sha) is None
    assert not path.exists()


# --- commits ---

def test_commit_round_trip(cache):
    c, t = "c" * 40, "d" * 40
    assert cache.get_commit(c) is None
    cache.put_commit(c, t)
    assert cache.get_commit(c) == t
    with pytest.raises(ValueError):
        cache.put_commit(c, "nope")


def test_corrupt_commit(tmp_path):
    c = ObjectCache(tmp_path / "c")
    c.put_commit("c" * 40, "d" * 40)
    path = tmp_path / "c" / "commit" / "cc" / ("c" * 38)
    path.write_text("garbage")
    assert c.get_commit("c" * 40) is None
    assert not path.exists()


# --- stats ---

def test_stats(cache):
    data = b"hello"
    sha = blob_sha(data)
    cache.get_blob(sha)
    cache.put_blob(sha, data)
    cache.get_blob(sha)
    cache.get_blob(sha)
    assert (cache.stats.hits, cache.stats.misses, cache.stats.bytes_stored) == (2, 1, 5)


# --- atomic writes ---

def test_no_temp_files_left(tmp_path):
    c = ObjectCache(tmp_path / "c")
    for i in range(5):
        d = f"x{i}".encode()
        c.put_blob(blob_sha(d), d)
    files = [p for p in (tmp_path / "c").rglob("*") if p.is_file()]
    assert len(files) == 5


def test_failed_write_leaves_nothing(tmp_path, monkeypatch):
    c = ObjectCache(tmp_path / "c")
    data = b"payload"
    sha = blob_sha(data)

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        c.put_blob(sha, data)
    monkeypatch.undo()
    assert c.get_blob(sha) is None
    assert [p for p in (tmp_path / "c").rglob("*") if p.is_file()] == []


def test_concurrent_writers(tmp_path):
    c = ObjectCache(tmp_path / "c")
    data = os.urandom(200_000)
    sha = blob_sha(data)
    barrier = threading.Barrier(8)
    errors = []

    def worker():
        barrier.wait()
        try:
            c.put_blob(sha, data)
        except Exception as e:     # pragma: no cover
            errors.append(e)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert c.get_blob(sha) == data


# --- layered ---

def test_layered(tmp_path):
    local = ObjectCache(tmp_path / "local")
    shared = ObjectCache(tmp_path / "shared")
    data = b"shared data"
    sha = blob_sha(data)
    shared.put_blob(sha, data)
    lc = LayeredCache(local, shared)
    assert local.get_blob(sha) is None
    assert lc.get_blob(sha) == data
    assert (tmp_path / "local" / "blob" / sha[:2] / sha[2:]).exists()   # copied into local


def test_layered_writes_local_only(tmp_path):
    local = ObjectCache(tmp_path / "local")
    shared = ObjectCache(tmp_path / "shared")
    lc = LayeredCache(local, shared)
    lc.put_commit("c" * 40, "d" * 40)
    assert local.get_commit("c" * 40) == "d" * 40
    assert shared.get_commit("c" * 40) is None


def test_layered_tree_and_miss(tmp_path, repo):
    local = ObjectCache(tmp_path / "local")
    shared = ObjectCache(tmp_path / "shared")
    entries = ls_tree(repo)
    sha = tree_sha(entries)
    shared.put_tree(sha, entries)
    lc = LayeredCache(local, shared)
    assert lc.get_tree(sha) == entries
    assert local.get_tree(sha) == entries
    assert lc.get_blob(blob_sha(b"nope")) is None


def test_layered_without_shared(tmp_path):
    lc = LayeredCache(ObjectCache(tmp_path / "local"))
    assert lc.get_blob(blob_sha(b"x")) is None
