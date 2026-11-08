import errno
import os
import stat
import subprocess
import sys
import time
import types

import pytest

from agentcommit import cli, fusemount
from agentcommit.fusemount import FuseUnavailable, LazyOps, load_fuse, mount
from agentcommit.lazyfs import LazyTree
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
    (w / "README.md").write_text("hello\n")
    (w / "src").mkdir()
    (w / "src" / "app.py").write_text("x = 1\n")
    (w / "run.sh").write_text("#!/bin/sh\n")
    os.chmod(w / "run.sh", 0o755)
    os.symlink("README.md", w / "link")
    git(w, "add", ".")
    git(w, "update-index", "--add", "--cacheinfo", "160000,1111111111111111111111111111111111111111,vendor")
    git(w, "commit", "-q", "-m", "seed")
    root = tmp_path / "repos"
    root.mkdir()
    bare = root / "myapp.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(w), str(bare)], check=True,
                   env={**os.environ, **ENV_BASE})
    store = ObjectStore(LocalSource(bare), ObjectCache(tmp_path / "cache"))
    ops = LazyOps(LazyTree(store, "main"), uid=1000, gid=1000, now=1234.0)
    mnt = tmp_path / "mnt"
    mnt.mkdir()
    return {"root": root, "bare": bare, "ops": ops, "tmp": tmp_path, "mnt": mnt}


def oserr(fn, *args):
    with pytest.raises(OSError) as exc:
        fn(*args)
    return exc.value.errno


# --- import safety ---

def test_importing_does_not_load_fuse():
    code = "import agentcommit.fusemount, agentcommit.cli, sys; print('mfusepy' in sys.modules)"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout
    assert out.strip() == "False"


def test_load_fuse_missing(monkeypatch):
    real_import = __import__

    def fake_import(name, *a, **k):
        if name == "mfusepy":
            raise ImportError("no module")
        return real_import(name, *a, **k)

    monkeypatch.setattr("builtins.__import__", fake_import)
    with pytest.raises(FuseUnavailable, match=r"agentcommit\[fuse\]"):
        load_fuse()


def test_load_fuse_no_libfuse(monkeypatch):
    real_import = __import__

    def fake_import(name, *a, **k):
        if name == "mfusepy":
            raise OSError("Unable to find libfuse")
        return real_import(name, *a, **k)

    monkeypatch.setattr("builtins.__import__", fake_import)
    with pytest.raises(FuseUnavailable, match="macFUSE"):
        load_fuse()


# --- getattr ---

def test_getattr_root_and_dir(env):
    ops = env["ops"]
    for path in ("/", "/src"):
        a = ops.getattr(path)
        assert stat.S_ISDIR(a["st_mode"]) and stat.S_IMODE(a["st_mode"]) == 0o555
        assert a["st_nlink"] == 2
    a = ops.getattr("/")
    assert (a["st_uid"], a["st_gid"]) == (1000, 1000)
    assert a["st_mtime"] == a["st_atime"] == a["st_ctime"] == 1234.0


def test_getattr_files(env):
    ops = env["ops"]
    f = ops.getattr("/README.md")
    assert stat.S_ISREG(f["st_mode"]) and stat.S_IMODE(f["st_mode"]) == 0o444
    assert f["st_size"] == 6 and f["st_nlink"] == 1
    x = ops.getattr("/run.sh")
    assert stat.S_IMODE(x["st_mode"]) == 0o555
    link = ops.getattr("/link")
    assert stat.S_ISLNK(link["st_mode"]) and link["st_size"] == len("README.md")
    sub = ops.getattr("/vendor")
    assert stat.S_ISDIR(sub["st_mode"]) and sub["st_size"] == 0


def test_getattr_errors(env):
    assert oserr(env["ops"].getattr, "/nope") == errno.ENOENT
    assert oserr(env["ops"].getattr, "/README.md/x") == errno.ENOTDIR


# --- readdir / read / readlink ---

def test_readdir(env):
    assert env["ops"].readdir("/", None) == [".", "..", "README.md", "link", "run.sh", "src", "vendor"]
    assert env["ops"].readdir("/src", None) == [".", "..", "app.py"]
    assert env["ops"].readdir("/vendor", None) == [".", ".."]
    assert oserr(env["ops"].readdir, "/README.md", None) == errno.ENOTDIR


def test_read(env):
    ops = env["ops"]
    assert ops.read("/README.md", 100, 0, None) == b"hello\n"
    assert ops.read("/README.md", 3, 1, None) == b"ell"
    assert ops.read("/src/app.py", 4096, 0, None) == b"x = 1\n"
    assert oserr(ops.read, "/src", 10, 0, None) == errno.EISDIR
    assert oserr(ops.read, "/missing", 10, 0, None) == errno.ENOENT


def test_readlink(env):
    assert env["ops"].readlink("/link") == "README.md"
    assert oserr(env["ops"].readlink, "/README.md") == errno.EINVAL


def test_open(env):
    ops = env["ops"]
    assert ops.open("/README.md", os.O_RDONLY) == 0
    for flags in (os.O_WRONLY, os.O_RDWR, os.O_RDONLY | os.O_APPEND, os.O_RDONLY | os.O_CREAT,
                  os.O_RDONLY | os.O_TRUNC):
        assert oserr(ops.open, "/README.md", flags) == errno.EROFS
    assert oserr(ops.open, "/nope", os.O_RDONLY) == errno.ENOENT
    assert oserr(ops.open, "/src", os.O_RDONLY) == errno.EISDIR


@pytest.mark.parametrize("op,args", [
    ("write", ("/README.md", b"x", 0, None)), ("create", ("/new", 0o644)), ("truncate", ("/README.md", 0)),
    ("unlink", ("/README.md",)), ("mkdir", ("/d", 0o755)), ("rmdir", ("/src",)),
    ("rename", ("/README.md", "/R")), ("symlink", ("/s", "README.md")), ("link", ("/l", "/README.md")),
    ("chmod", ("/README.md", 0o777)), ("chown", ("/README.md", 0, 0)), ("utimens", ("/README.md", None)),
    ("setxattr", ("/README.md", "user.x", b"1", 0)), ("removexattr", ("/README.md", "user.x")),
])
def test_read_only(env, op, args):
    assert oserr(getattr(env["ops"], op), *args) == errno.EROFS


def test_statfs(env):
    s = env["ops"].statfs("/")
    assert s["f_bsize"] == 4096 and s["f_namemax"] == 255


def test_call_dispatch(env):
    ops = env["ops"]
    assert ops("readlink", "/link") == "README.md"
    assert oserr(ops, "bogus_op", "/") == errno.ENOSYS
    assert oserr(ops, "_private", "/") == errno.ENOSYS


def test_default_ids_and_time(env):
    ops = LazyOps(LazyTree(ObjectStore(LocalSource(env["bare"]), ObjectCache(env["tmp"] / "c2")), "main"))
    a = ops.getattr("/")
    assert a["st_uid"] == os.getuid() and a["st_gid"] == os.getgid()
    assert abs(a["st_mtime"] - time.time()) < 60


# --- mount() with a fake FUSE module ---

class FakeFuseModule(types.SimpleNamespace):
    def __init__(self):
        calls = []

        def FUSE(operations, mountpoint, **kwargs):
            calls.append((operations, mountpoint, kwargs))

        super().__init__(FUSE=FUSE, calls=calls)


def test_mount_uses_fuse(env):
    fake = FakeFuseModule()
    tree = LazyTree(ObjectStore(LocalSource(env["bare"]), ObjectCache(env["tmp"] / "c3")), "main")
    mount(tree, env["mnt"], fuse=fake)
    (ops, mp, kwargs), = fake.calls
    assert isinstance(ops, LazyOps)
    assert mp == str(env["mnt"])
    assert kwargs == {"foreground": True, "ro": True}
    assert ops("readlink", "/link") == "README.md"


# --- CLI ---

def run_cli(capsys, *argv):
    code = cli.main(["mount", *argv])
    out, err = capsys.readouterr()
    return code, out, err


def local_args(env, *extra):
    return ["--repos-root", str(env["root"]), "--repo", "myapp", "--rev", "main",
            "--mountpoint", str(env["mnt"]), "--cache-dir", str(env["tmp"] / "clicache"), *extra]


def test_cli_local_mount(capsys, env, monkeypatch):
    fake = FakeFuseModule()
    monkeypatch.setattr(fusemount, "load_fuse", lambda: fake)
    code, _, err = run_cli(capsys, *local_args(env))
    assert code == 0, err
    (ops, mp, kwargs), = fake.calls
    assert mp == str(env["mnt"]) and kwargs["ro"] is True
    assert ops.read("/README.md", 100, 0, None) == b"hello\n"


def test_cli_fuse_unavailable(capsys, env, monkeypatch):
    def broken():
        raise FuseUnavailable("install agentcommit[fuse] and macFUSE")

    monkeypatch.setattr(fusemount, "load_fuse", broken)
    code, _, err = run_cli(capsys, *local_args(env))
    assert code == 1 and err.startswith("agentcommit: ") and "macFUSE" in err


def test_cli_server_mount_with_token_file(capsys, env, monkeypatch):
    from fastapi.testclient import TestClient
    from agentcommit import objclient
    from agentcommit.server import create_app
    from agentcommit.tokens import create_token

    db = env["tmp"] / "data" / "server.db"
    app_client = TestClient(create_app(env["root"], db, require_auth=True))
    _, secret = create_token(db, repo="myapp", branches=["agent/*"], paths=[], actions=["read"])
    token_file = env["tmp"] / "token"
    token_file.write_text(secret + "\n")
    real_http = objclient.HttpSource
    monkeypatch.setattr(objclient, "HttpSource",
                        lambda base_url, repo, token=None, client=None: real_http(base_url, repo, token=token, client=app_client))
    fake = FakeFuseModule()
    monkeypatch.setattr(fusemount, "load_fuse", lambda: fake)
    code, _, err = run_cli(capsys, "--server", "http://testserver", "--repo", "myapp", "--rev", "main",
                           "--mountpoint", str(env["mnt"]), "--cache-dir", str(env["tmp"] / "c4"),
                           "--token-file", str(token_file))
    assert code == 0, err
    assert fake.calls[0][0].read("/README.md", 100, 0, None) == b"hello\n"


def test_cli_has_no_token_option(capsys, env):
    with pytest.raises(SystemExit):
        cli.main(["mount", *local_args(env), "--token", "abc"])


@pytest.mark.parametrize("change", [
    "both", "neither", "bad-repo", "missing-mountpoint", "nonempty-mountpoint", "bad-rev", "bad-token-file",
])
def test_cli_errors(capsys, env, monkeypatch, change):
    fake = FakeFuseModule()
    monkeypatch.setattr(fusemount, "load_fuse", lambda: fake)
    args = local_args(env)
    if change == "both":
        args += ["--server", "http://testserver"]
    elif change == "neither":
        i = args.index("--repos-root")
        del args[i:i + 2]
    elif change == "bad-repo":
        args[args.index("myapp")] = "nope"
    elif change == "missing-mountpoint":
        args[args.index(str(env["mnt"]))] = str(env["tmp"] / "does-not-exist")
    elif change == "nonempty-mountpoint":
        (env["mnt"] / "x").write_text("x")
    elif change == "bad-rev":
        args[args.index("main")] = "no-such-branch"
    elif change == "bad-token-file":
        i = args.index("--repos-root")
        del args[i:i + 2]
        args += ["--server", "http://testserver", "--token-file", str(env["tmp"] / "no-token")]
    code, out, err = run_cli(capsys, *args)
    assert code == 1 and err.startswith("agentcommit: ")
    assert fake.calls == []


# --- a real mount, only where FUSE is available and explicitly enabled ---

def _fuse_ready():
    if os.environ.get("AGENTCOMMIT_TEST_FUSE") != "1":
        return False
    try:
        load_fuse()
        return True
    except FuseUnavailable:
        return False


@pytest.mark.skipif(not _fuse_ready(), reason="set AGENTCOMMIT_TEST_FUSE=1 on a machine with FUSE")
def test_real_mount(env):
    proc = subprocess.Popen([sys.executable, "-m", "agentcommit.cli", "mount", *local_args(env)])
    try:
        for _ in range(100):
            if (env["mnt"] / "README.md").exists():
                break
            time.sleep(0.1)
        assert (env["mnt"] / "README.md").read_text() == "hello\n"
        assert sorted(os.listdir(env["mnt"])) == ["README.md", "link", "run.sh", "src", "vendor"]
        with pytest.raises(OSError):
            (env["mnt"] / "new.txt").write_text("x")
    finally:
        unmount = ["fusermount", "-u"] if sys.platform.startswith("linux") else ["umount"]
        subprocess.run([*unmount, str(env["mnt"])], check=False)
        proc.wait(timeout=10)


def test_cli_server_unreachable(capsys, env, monkeypatch):
    fake = FakeFuseModule()
    monkeypatch.setattr(fusemount, "load_fuse", lambda: fake)
    code, out, err = run_cli(capsys, "--server", "http://127.0.0.1:9", "--repo", "myapp", "--rev", "main",
                             "--mountpoint", str(env["mnt"]), "--cache-dir", str(env["tmp"] / "c5"))
    assert code == 1 and err.startswith("agentcommit: ")
    assert fake.calls == []
