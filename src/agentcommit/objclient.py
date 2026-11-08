"""Object sources (HTTP and local) and a caching object store."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from urllib.parse import quote

import httpx

from .objcache import TreeEntry

_SHA40 = re.compile(r"[0-9a-f]{40}")


class HttpSource:
    """Fetch objects from the agentcommit object endpoints."""

    def __init__(self, base_url: str, repo: str, token: str | None = None, client=None):
        self.repo = repo
        self.token = token
        self.client = client or httpx.Client(base_url=base_url, timeout=60)

    def _get(self, path: str) -> httpx.Response:
        headers = {}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        response = self.client.get(path, headers=headers)
        if response.status_code == 200:
            return response
        if response.status_code == 404:
            raise KeyError(f"object not found: {path}")
        if response.status_code in (401, 403):
            raise PermissionError(f"not allowed: {path}")
        raise RuntimeError(
            f"unexpected response {response.status_code} for {path}"
        )

    def commit(self, rev: str) -> tuple[str, str]:
        path = f"/repos/{self.repo}/commits/{quote(rev, safe='/')}"
        data = self._get(path).json()
        return data["sha"], data["tree"]

    def tree(self, sha: str) -> list[TreeEntry]:
        data = self._get(f"/repos/{self.repo}/trees/{sha}").json()
        return [
            TreeEntry(
                name=entry["name"],
                mode=entry["mode"],
                type=entry["type"],
                sha=entry["sha"],
                size=entry.get("size"),
            )
            for entry in data["entries"]
        ]

    def blob(self, sha: str) -> bytes:
        return self._get(f"/repos/{self.repo}/blobs/{sha}").content


class LocalSource:
    """Read objects straight from a bare repository with git."""

    def __init__(self, repo_path):
        self.repo_path = Path(repo_path)

    def _run(self, args: list[str]) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            ["git", "-C", str(self.repo_path), *args],
            capture_output=True,
        )

    def _rev_parse(self, rev: str) -> str:
        proc = self._run(["rev-parse", "--verify", "--quiet", rev])
        sha = proc.stdout.decode("utf-8").strip()
        if proc.returncode != 0 or not sha:
            raise KeyError(f"unknown revision: {rev!r}")
        return sha

    def _type(self, sha: str) -> str:
        if not isinstance(sha, str) or _SHA40.fullmatch(sha) is None:
            raise KeyError(f"invalid object sha: {sha!r}")
        proc = self._run(["cat-file", "-t", sha])
        kind = proc.stdout.decode("utf-8").strip()
        if proc.returncode != 0 or not kind:
            raise KeyError(f"unknown object: {sha!r}")
        return kind

    def commit(self, rev: str) -> tuple[str, str]:
        if not isinstance(rev, str) or not rev or rev.startswith("-"):
            raise KeyError(f"invalid revision: {rev!r}")
        sha = self._rev_parse(f"{rev}^{{commit}}")
        tree = self._rev_parse(f"{sha}^{{tree}}")
        return sha, tree

    def tree(self, sha: str) -> list[TreeEntry]:
        if self._type(sha) != "tree":
            raise KeyError(f"object is not a tree: {sha!r}")
        proc = self._run(["ls-tree", "-l", "-z", sha])
        if proc.returncode != 0:
            raise KeyError(f"unknown tree: {sha!r}")
        entries: list[TreeEntry] = []
        for record in proc.stdout.decode("utf-8").split("\0"):
            if not record:
                continue
            meta, _, name = record.partition("\t")
            fields = meta.split()
            if len(fields) < 4:
                continue
            mode, kind, object_sha, size = fields[:4]
            if kind not in ("blob", "tree", "commit"):
                continue
            entries.append(
                TreeEntry(
                    name=name,
                    mode=mode,
                    type=kind,
                    sha=object_sha,
                    size=int(size) if size != "-" else None,
                )
            )
        return entries

    def blob(self, sha: str) -> bytes:
        if self._type(sha) != "blob":
            raise KeyError(f"object is not a blob: {sha!r}")
        proc = self._run(["cat-file", "blob", sha])
        if proc.returncode != 0:
            raise KeyError(f"unknown blob: {sha!r}")
        return proc.stdout


class ObjectStore:
    """Read objects through a cache, counting source fetches."""

    def __init__(self, source, cache):
        self.source = source
        self.cache = cache
        self.fetched_objects = 0
        self.fetched_bytes = 0

    def commit(self, rev: str) -> tuple[str, str]:
        if isinstance(rev, str) and _SHA40.fullmatch(rev) is not None:
            tree = self.cache.get_commit(rev)
            if tree is not None:
                return rev, tree
        sha, tree = self.source.commit(rev)
        self.fetched_objects += 1
        self.cache.put_commit(sha, tree)
        return sha, tree

    def tree(self, sha: str) -> list[TreeEntry]:
        entries = self.cache.get_tree(sha)
        if entries is not None:
            return entries
        entries = self.source.tree(sha)
        self.fetched_objects += 1
        self.cache.put_tree(sha, entries)
        return entries

    def blob(self, sha: str) -> bytes:
        data = self.cache.get_blob(sha)
        if data is not None:
            return data
        data = self.source.blob(sha)
        self.fetched_objects += 1
        self.fetched_bytes += len(data)
        self.cache.put_blob(sha, data)
        return data
