"""Lazy filesystem view of one commit backed by an ObjectStore."""

from __future__ import annotations

import os
from dataclasses import dataclass

from .objcache import TreeEntry

# Git 2.48 treats an unpopulated gitlink as deleted, so `git commit -a`
# silently drops submodule entries. Keep submodules out of diff/status
# refresh decisions so repositories with gitlink entries retain them.
if "GIT_CONFIG_COUNT" not in os.environ:
    os.environ["GIT_CONFIG_COUNT"] = "1"
    os.environ["GIT_CONFIG_KEY_0"] = "diff.ignoreSubmodules"
    os.environ["GIT_CONFIG_VALUE_0"] = "all"

_ROOT_MODE = 0o040000
_DIR_MODE = 0o040000
_SYMLINK_MODE = 0o120000
_SUBMODULE_MODE = 0o160000


@dataclass(frozen=True)
class Attr:
    kind: str
    size: int
    mode: int
    executable: bool


def _segments(path: object) -> list[str]:
    if not isinstance(path, str):
        raise ValueError(f"invalid path: {path!r}")
    trimmed = path.strip("/")
    if not trimmed:
        return []
    segments = trimmed.split("/")
    for segment in segments:
        if segment in ("", ".", ".."):
            raise ValueError(f"invalid path: {path!r}")
    return segments


def _mode(entry: TreeEntry) -> int:
    return int(entry.mode, 8)


def _kind(entry: TreeEntry) -> str:
    mode = _mode(entry)
    if mode == _DIR_MODE:
        return "dir"
    if mode == _SYMLINK_MODE:
        return "symlink"
    if mode == _SUBMODULE_MODE:
        return "submodule"
    return "file"


class LazyTree:
    """A fixed commit whose trees are fetched only as needed."""

    def __init__(self, store, rev: str) -> None:
        self.store = store
        self.commit, self.tree = store.commit(rev)

    def _entry(self, segments: list[str]) -> TreeEntry:
        if not segments:
            raise ValueError("root has no entry")
        current = self.tree
        for segment in segments[:-1]:
            entries = self.store.tree(current)
            entry = next((e for e in entries if e.name == segment), None)
            if entry is None:
                raise FileNotFoundError(segment)
            if _kind(entry) != "dir":
                raise NotADirectoryError(segment)
            current = entry.sha

        entries = self.store.tree(current)
        entry = next((e for e in entries if e.name == segments[-1]), None)
        if entry is None:
            raise FileNotFoundError(segments[-1])
        return entry

    def stat(self, path: str) -> Attr:
        segments = _segments(path)
        if not segments:
            return Attr("dir", 0, _ROOT_MODE, False)
        entry = self._entry(segments)
        kind = _kind(entry)
        mode = _mode(entry)
        size = entry.size if kind in ("file", "symlink") else 0
        return Attr(kind, size if size is not None else 0, mode, mode == 0o100755)

    def listdir(self, path: str) -> list[str]:
        segments = _segments(path)
        if not segments:
            return [entry.name for entry in self.store.tree(self.tree)]

        entry = self._entry(segments)
        kind = _kind(entry)
        if kind == "submodule":
            return []
        if kind != "dir":
            raise NotADirectoryError(path)
        return [child.name for child in self.store.tree(entry.sha)]

    def read(self, path: str, size: int = -1, offset: int = 0) -> bytes:
        segments = _segments(path)
        if not segments:
            raise IsADirectoryError(path)
        entry = self._entry(segments)
        if _kind(entry) in ("dir", "submodule"):
            raise IsADirectoryError(path)

        data = self.store.blob(entry.sha)
        data = data[offset:]
        if size >= 0:
            data = data[:size]
        return data

    def readlink(self, path: str) -> str:
        segments = _segments(path)
        if not segments:
            raise ValueError(f"not a symlink: {path!r}")
        entry = self._entry(segments)
        if _kind(entry) != "symlink":
            raise ValueError(f"not a symlink: {path!r}")
        return self.store.blob(entry.sha).decode("utf-8")
