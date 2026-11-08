"""Content-addressed disk cache for git blobs, trees, and commit trees."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

_HEX = frozenset("0123456789abcdef")


@dataclass
class TreeEntry:
    """One entry in a git tree object."""

    name: str
    mode: str
    type: str
    sha: str
    size: int | None = None


@dataclass
class CacheStats:
    hits: int = 0
    misses: int = 0
    bytes_stored: int = 0


def _validate_sha(sha: object) -> str:
    if (
        not isinstance(sha, str)
        or len(sha) != 40
        or any(char not in _HEX for char in sha)
    ):
        raise ValueError(f"invalid sha: {sha!r}")
    return sha


def blob_sha(data: bytes) -> str:
    """Return git's object id for a blob with the given content."""
    header = b"blob %d\0" % len(data)
    return hashlib.sha1(header + data).hexdigest()


def _normalize_mode(mode: object) -> str:
    text = str(mode).lstrip("0")
    if not text:
        raise ValueError(f"invalid mode: {mode!r}")
    return text


def _sort_key(entry: TreeEntry) -> bytes:
    suffix = "/" if entry.type == "tree" or _normalize_mode(entry.mode) == "40000" else ""
    return entry.name.encode("utf-8") + suffix.encode()


def _serialize_tree(entries: list[TreeEntry]) -> bytes:
    parts = []
    for entry in sorted(entries, key=_sort_key):
        name = entry.name.encode("utf-8")
        if not name or b"\0" in name or b"/" in name:
            raise ValueError(f"invalid tree entry name: {entry.name!r}")
        sha = bytes.fromhex(_validate_sha(entry.sha))
        parts.append(_normalize_mode(entry.mode).encode() + b" " + name + b"\0" + sha)
    return b"".join(parts)


def tree_sha(entries: list[TreeEntry]) -> str:
    """Return git's object id for the tree described by ``entries``."""
    body = _serialize_tree(entries)
    header = b"tree %d\0" % len(body)
    return hashlib.sha1(header + body).hexdigest()


class ObjectCache:
    """A directory of cached git objects, keyed by object id."""

    def __init__(self, root):
        self.root = Path(root)
        self.stats = CacheStats()

    def _path(self, category: str, sha: str) -> Path:
        return self.root / category / sha[:2] / sha[2:]

    def _read(self, category: str, sha: str) -> bytes | None:
        path = self._path(category, sha)
        try:
            return path.read_bytes()
        except OSError:
            return None

    def _discard(self, category: str, sha: str) -> None:
        try:
            self._path(category, sha).unlink()
        except OSError:
            pass

    def _store(self, category: str, sha: str, data: bytes) -> None:
        path = self._path(category, sha)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            os.replace(temp_name, path)
        except BaseException:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise

    def get_blob(self, sha: str) -> bytes | None:
        """Return the cached blob, or ``None`` when missing or corrupt."""
        sha = _validate_sha(sha)
        data = self._read("blob", sha)
        if data is None:
            self.stats.misses += 1
            return None
        if blob_sha(data) != sha:
            self._discard("blob", sha)
            self.stats.misses += 1
            return None
        self.stats.hits += 1
        return data

    def put_blob(self, sha: str, data: bytes) -> None:
        """Store ``data`` after checking it hashes to ``sha``."""
        sha = _validate_sha(sha)
        if not isinstance(data, (bytes, bytearray)):
            raise ValueError("blob data must be bytes")
        data = bytes(data)
        if blob_sha(data) != sha:
            raise ValueError("blob content does not match sha")
        self._store("blob", sha, data)
        self.stats.bytes_stored += len(data)

    def get_tree(self, sha: str) -> list[TreeEntry] | None:
        """Return the cached tree entries in git order, or ``None``."""
        sha = _validate_sha(sha)
        raw = self._read("tree", sha)
        if raw is None:
            self.stats.misses += 1
            return None
        try:
            records = json.loads(raw.decode("utf-8"))
            entries = [
                TreeEntry(
                    name=record["name"],
                    mode=record["mode"],
                    type=record["type"],
                    sha=record["sha"],
                    size=record.get("size"),
                )
                for record in records
            ]
            valid = tree_sha(entries) == sha
        except (KeyError, TypeError, ValueError, UnicodeDecodeError):
            valid = False
            entries = []
        if not valid:
            self._discard("tree", sha)
            self.stats.misses += 1
            return None
        self.stats.hits += 1
        return entries

    def put_tree(self, sha: str, entries: list[TreeEntry]) -> None:
        """Store ``entries`` after checking they hash to ``sha``."""
        sha = _validate_sha(sha)
        entries = list(entries)
        if tree_sha(entries) != sha:
            raise ValueError("tree content does not match sha")
        ordered = sorted(entries, key=_sort_key)
        payload = [
            {
                "name": entry.name,
                "mode": entry.mode,
                "type": entry.type,
                "sha": entry.sha,
                "size": entry.size,
            }
            for entry in ordered
        ]
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._store("tree", sha, data)
        self.stats.bytes_stored += len(data)

    def get_commit(self, sha: str) -> str | None:
        """Return the root tree sha cached for a commit, or ``None``."""
        sha = _validate_sha(sha)
        raw = self._read("commit", sha)
        if raw is None:
            self.stats.misses += 1
            return None
        try:
            tree = raw.decode("ascii").strip()
            _validate_sha(tree)
        except (UnicodeDecodeError, ValueError):
            self._discard("commit", sha)
            self.stats.misses += 1
            return None
        self.stats.hits += 1
        return tree

    def put_commit(self, sha: str, tree: str) -> None:
        """Cache the mapping from a commit sha to its root tree sha."""
        sha = _validate_sha(sha)
        tree = _validate_sha(tree)
        data = (tree + "\n").encode("ascii")
        self._store("commit", sha, data)
        self.stats.bytes_stored += len(data)


class LayeredCache:
    """A local cache backed by a shared cache, copying hits into the local one."""

    def __init__(self, local: ObjectCache, shared: ObjectCache | None = None):
        self.local = local
        self.shared = shared
        self.stats = local.stats

    def get_blob(self, sha: str) -> bytes | None:
        data = self.local.get_blob(sha)
        if data is not None or self.shared is None:
            return data
        data = self.shared.get_blob(sha)
        if data is not None:
            self.local.put_blob(sha, data)
        return data

    def put_blob(self, sha: str, data: bytes) -> None:
        self.local.put_blob(sha, data)

    def get_tree(self, sha: str) -> list[TreeEntry] | None:
        entries = self.local.get_tree(sha)
        if entries is not None or self.shared is None:
            return entries
        entries = self.shared.get_tree(sha)
        if entries is not None:
            self.local.put_tree(sha, entries)
        return entries

    def put_tree(self, sha: str, entries: list[TreeEntry]) -> None:
        self.local.put_tree(sha, entries)

    def get_commit(self, sha: str) -> str | None:
        tree = self.local.get_commit(sha)
        if tree is not None or self.shared is None:
            return tree
        tree = self.shared.get_commit(sha)
        if tree is not None:
            self.local.put_commit(sha, tree)
        return tree

    def put_commit(self, sha: str, tree: str) -> None:
        self.local.put_commit(sha, tree)
