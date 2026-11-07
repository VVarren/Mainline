"""Claude Code PreToolUse hook that adds provenance trailers to git commits.

The hook rewrites ``git commit`` invocations so the resulting commit message
carries ``Session-Id`` and ``Agent-Model`` trailers. It never approves or
blocks a command; it only replaces the command text when it can safely do so.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys

_SAFE_VALUE = re.compile(r"[A-Za-z0-9._:@/+-]+")

# Shell operators that separate commands. Longest first so ``||`` wins over
# ``|`` and ``&&`` over ``&``.
_OPERATORS = ("&&", "||", ";", "|")


def _split_segments(command: str) -> list[tuple[int, int]]:
    """Return ``(start, end)`` spans of command segments.

    Operators outside quotes are treated as separators. The spans exclude the
    operators themselves, so inserting at ``end`` places text just before the
    next operator.
    """
    spans: list[tuple[int, int]] = []
    start = 0
    i = 0
    quote: str | None = None
    n = len(command)
    while i < n:
        ch = command[i]
        if quote is not None:
            if ch == "\\" and quote == '"':
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            i += 1
            continue
        if ch == "\\":
            i += 2
            continue
        matched = None
        for op in _OPERATORS:
            if command.startswith(op, i):
                matched = op
                break
        if matched is not None:
            spans.append((start, i))
            i += len(matched)
            start = i
            continue
        i += 1
    spans.append((start, n))
    return spans


def _is_commit_segment(segment: str) -> bool:
    """Return True when the segment invokes ``git commit``."""
    try:
        tokens = shlex.split(segment)
    except ValueError:
        return False
    if not tokens or tokens[0] != "git":
        return False

    i = 1
    while i < len(tokens):
        token = tokens[i]
        if token == "commit":
            return True
        if token in ("-C", "-c", "--git-dir", "--work-tree"):
            i += 2
            continue
        if token.startswith("-"):
            i += 1
            continue
        return False
    return False


def is_git_commit(command: str) -> bool:
    """Return True when any segment of ``command`` invokes ``git commit``."""
    if not command:
        return False
    return any(
        _is_commit_segment(command[start:end])
        for start, end in _split_segments(command)
    )


def _safe(value: str) -> bool:
    return bool(value) and _SAFE_VALUE.fullmatch(value) is not None


def add_trailers(command: str, session_id: str, model: str) -> str:
    """Add ``Session-Id`` and ``Agent-Model`` trailers to git commit commands.

    Returns ``command`` unchanged when it contains no commit segment, already
    has a ``Session-Id:`` trailer, cannot be tokenized, or when either value is
    empty or contains unsafe characters.
    """
    if not command:
        return command
    if "Session-Id:" in command:
        return command
    if not _safe(session_id) or not _safe(model):
        return command

    try:
        spans = _split_segments(command)
    except ValueError:
        return command

    trailers = (
        f' --trailer "Session-Id: {session_id}"'
        f' --trailer "Agent-Model: {model}"'
    )

    pieces: list[str] = []
    last = 0
    changed = False
    for start, end in spans:
        segment = command[start:end]
        if _is_commit_segment(segment):
            pieces.append(command[last:end])
            pieces.append(trailers)
            last = end
            changed = True
    if not changed:
        return command
    pieces.append(command[last:])
    return "".join(pieces)


def main() -> int:
    """Read PreToolUse hook JSON from stdin and emit rewritten input."""
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw)
    except (ValueError, OSError):
        return 0

    if not isinstance(payload, dict):
        return 0
    if payload.get("tool_name") != "Bash":
        return 0

    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return 0

    command = tool_input.get("command")
    if not isinstance(command, str):
        return 0

    session_id = payload.get("session_id")
    if not isinstance(session_id, str):
        session_id = ""
    model = os.environ.get("AGENTCOMMIT_MODEL", "unknown")

    updated_command = add_trailers(command, session_id, model)
    if updated_command == command:
        return 0

    updated_input = dict(tool_input)
    updated_input["command"] = updated_command
    output = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "updatedInput": updated_input,
        }
    }
    print(json.dumps(output))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
