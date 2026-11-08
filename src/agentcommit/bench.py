"""Benchmark lazy checkout against a full clone."""

from __future__ import annotations

import os
import random
import stat
import subprocess
import tempfile
import time
from pathlib import Path

from .lazyfs import LazyTree
from .objcache import ObjectCache
from .objclient import LocalSource, ObjectStore

_HEX = "0123456789abcdef"


def _git(repo, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def make_repo(
    path,
    files: int = 200,
    dirs: int = 20,
    size: int = 1000,
    seed: int = 0,
) -> Path:
    """Create a deterministic bare repo with one commit on ``main``."""
    path = Path(path)
    if path.exists():
        raise FileExistsError(f"path already exists: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)

    rng = random.Random(seed)
    with tempfile.TemporaryDirectory(prefix="agentcommit-bench-") as work:
        work_path = Path(work)
        init = subprocess.run(
            ["git", "init", "-q", "-b", "main", str(work_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        if init.returncode != 0:
            raise RuntimeError(init.stderr.strip() or "git init failed")

        for index in range(files):
            directory = work_path / f"d{index % dirs:02d}"
            directory.mkdir(exist_ok=True)
            content = "".join(rng.choice(_HEX) for _ in range(size))
            (directory / f"f{index:04d}.txt").write_text(content)

        env = dict(os.environ)
        env.update(
            GIT_AUTHOR_NAME="agentcommit",
            GIT_AUTHOR_EMAIL="agentcommit@localhost",
            GIT_COMMITTER_NAME="agentcommit",
            GIT_COMMITTER_EMAIL="agentcommit@localhost",
        )
        for args in (("add", "-A"), ("commit", "-q", "-m", "seed")):
            proc = subprocess.run(
                ["git", "-C", str(work_path), *args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=env,
            )
            if proc.returncode != 0:
                raise RuntimeError(proc.stderr.strip() or f"git {args[0]} failed")

        clone = subprocess.run(
            ["git", "clone", "-q", "--bare", str(work_path), str(path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        if clone.returncode != 0:
            raise RuntimeError(clone.stderr.strip() or "git clone failed")
    return path


def _tree_bytes(path: Path) -> int:
    total = 0
    for root, _dirs, names in os.walk(path):
        for name in names:
            try:
                info = os.stat(os.path.join(root, name))
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode):
                total += info.st_size
    return total


def _repo_bytes(repo_path: Path, rev: str) -> int:
    listing = _git(repo_path, "ls-tree", "-r", "-l", rev)
    if listing.returncode != 0:
        raise KeyError(f"unknown revision: {rev!r}")
    total = 0
    for line in listing.stdout.splitlines():
        parts = line.split(None, 4)
        if len(parts) >= 4 and parts[1] == "blob":
            try:
                total += int(parts[3])
            except ValueError:
                continue
    return total


def compare(repo_path, rev: str, files: list[str]) -> dict:
    """Compare a full clone with lazily reading the listed files."""
    if not isinstance(files, list) or not files:
        raise ValueError("files must be a non-empty list")
    repo_path = Path(repo_path)

    with tempfile.TemporaryDirectory(prefix="agentcommit-bench-") as tmp:
        tmp_path = Path(tmp)
        check_store = ObjectStore(
            LocalSource(repo_path), ObjectCache(tmp_path / "check-cache")
        )
        check_tree = LazyTree(check_store, rev)
        for file_path in files:
            check_tree.stat(file_path)

        clone_path = tmp_path / "clone"
        started = time.perf_counter()
        clone = subprocess.run(
            [
                "git",
                "clone",
                "--no-checkout",
                "--quiet",
                str(repo_path),
                str(clone_path),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        if clone.returncode != 0:
            raise RuntimeError(clone.stderr.strip() or "git clone failed")
        checkout = subprocess.run(
            ["git", "-C", str(clone_path), "checkout", "--quiet", rev],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        if checkout.returncode != 0:
            raise RuntimeError(checkout.stderr.strip() or "git checkout failed")
        clone_seconds = time.perf_counter() - started
        clone_bytes = _tree_bytes(clone_path)

        store = ObjectStore(
            LocalSource(repo_path), ObjectCache(tmp_path / "lazy-cache")
        )
        lazy_started = time.perf_counter()
        tree = LazyTree(store, rev)
        first_seconds = 0.0
        for index, file_path in enumerate(files):
            tree.read(file_path)
            if index == 0:
                first_seconds = time.perf_counter() - lazy_started
        all_seconds = time.perf_counter() - lazy_started

        return {
            "clone": {"seconds": clone_seconds, "bytes_on_disk": clone_bytes},
            "lazy": {
                "first_file_seconds": first_seconds,
                "all_files_seconds": all_seconds,
                "objects_fetched": store.fetched_objects,
                "bytes_fetched": store.fetched_bytes,
            },
            "repo_bytes": _repo_bytes(repo_path, rev),
        }
