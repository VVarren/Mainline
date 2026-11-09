"""Pure scope checks for agent tokens.

The ``token`` argument is any object with ``repo``, ``branches``, ``paths`` and
``actions`` attributes. Nothing here touches the database or the network.
"""

from __future__ import annotations

from typing import Any


def repo_allowed(token: Any, repo: str) -> bool:
    """Return True when ``token`` grants access to ``repo``."""
    return token.repo == "*" or token.repo == repo


def action_allowed(token: Any, action: str) -> bool:
    """Return True when ``action`` is one of the token's allowed actions."""
    return action in token.actions


def branch_allowed(token: Any, branch: str) -> bool:
    """Return True when ``branch`` matches one of the token's patterns.

    A pattern ending in ``*`` matches any non-empty branch that starts with the
    part before the ``*``. Every other pattern needs an exact match.
    """
    if not branch:
        return False
    for pattern in token.branches:
        if pattern.endswith("*"):
            prefix = pattern[:-1]
            if len(branch) > len(prefix) and branch.startswith(prefix):
                return True
        elif branch == pattern:
            return True
    return False


def path_allowed(token: Any, path: str) -> bool:
    """Return True when ``path`` falls under one of the token's path prefixes.

    An empty ``token.paths`` allows every path, including the repo root. With
    restricted paths, a path is allowed only when it equals a prefix or sits
    under it as a whole folder name.
    """
    if not token.paths:
        return True
    if not path:
        return False
    for prefix in token.paths:
        prefix = prefix.rstrip("/")
        if path == prefix or path.startswith(prefix + "/"):
            return True
    return False


def has_full_path_access(token: Any) -> bool:
    """Return True when the token is not restricted to specific paths."""
    return not token.paths
