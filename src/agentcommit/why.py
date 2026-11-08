"""The ``why`` command: show which agent session wrote a line of code."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .store import db_path, get_session, open_store

USAGE = "usage: why <file>:<line> [--lines N]"


class _Parser(argparse.ArgumentParser):
    """ArgumentParser that exits 1 (not 2) on argument errors."""

    def error(self, message: str) -> None:  # type: ignore[override]
        self.print_usage(sys.stderr)
        print(f"why: {message}", file=sys.stderr)
        raise SystemExit(1)


def _fail(message: str) -> int:
    print(f"why: {message}", file=sys.stderr)
    return 1


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
    )


def _parse_target(target: str) -> tuple[str, int] | None:
    if ":" not in target:
        return None
    file_part, line_part = target.rsplit(":", 1)
    if not file_part:
        return None
    try:
        line = int(line_part)
    except ValueError:
        return None
    if line <= 0:
        return None
    return file_part, line


def _parse_porcelain(text: str) -> dict[str, str]:
    """Extract author metadata from ``git blame --porcelain`` output."""
    info: dict[str, str] = {}
    for raw in text.splitlines():
        if not raw:
            break
        key, _, value = raw.partition(" ")
        if key in ("author", "author-time", "author-tz"):
            info[key] = value
    return info


def _format_date(info: dict[str, str]) -> str:
    try:
        timestamp = int(info["author-time"])
        tz = info.get("author-tz", "+0000")
        sign = -1 if tz.startswith("-") else 1
        hours = int(tz[1:3])
        minutes = int(tz[3:5])
        offset = timezone(sign * timedelta(hours=hours, minutes=minutes))
        return datetime.fromtimestamp(timestamp, offset).strftime("%Y-%m-%d %H:%M:%S %z")
    except (KeyError, ValueError):
        return "unknown"


def _trailer(repo: Path, commit: str, key: str) -> str | None:
    result = _git(repo, "log", "-1", f"--format=%(trailers:key={key},valueonly)", commit)
    if result.returncode != 0:
        return None
    value = result.stdout.strip()
    return value or None


def _print_transcript(repo: Path, session_id: str, lines: int) -> None:
    path = db_path(repo)
    if not path.exists():
        print("transcript not found")
        return
    store = open_store(path)
    try:
        transcript = get_session(store, session_id)
    finally:
        store.close()
    if transcript is None:
        print("transcript not found")
        return
    entries = [e for raw in transcript.splitlines() for e in _render_entry(raw)]
    print(f"--- transcript (last {lines} entries) ---")
    print("\n".join(entries[-lines:]))


MAX_WIDTH = 200
_REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.DOTALL)


def _shorten(text: str) -> str:
    """Drop system reminders, collapse whitespace, and cap the length."""
    text = " ".join(_REMINDER.sub(" ", text).split())
    if len(text) > MAX_WIDTH:
        text = text[: MAX_WIDTH - 1] + "…"
    return text


def _text_of(content: object) -> str:
    """Flatten message or tool-result content into plain text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"
        )
    return ""


def _render_entry(raw: str) -> list[str]:
    """Turn one transcript line into zero or more short display lines.

    Only the conversation is kept: user prompts, Claude's replies, tool calls
    and tool results. Internal records (API requests, snapshots, metadata),
    thinking, meta messages and subagent entries are skipped. Lines that are
    not JSON are shown as-is, shortened.
    """
    raw = raw.strip()
    if not raw:
        return []
    try:
        entry = json.loads(raw)
    except ValueError:
        return [_shorten(raw)]
    if not isinstance(entry, dict):
        return [_shorten(raw)]
    if entry.get("type") not in ("user", "assistant") or entry.get("isMeta") or entry.get("isSidechain"):
        return []
    message = entry.get("message")
    if not isinstance(message, dict):
        return []
    content = message.get("content")

    out: list[str] = []
    if entry["type"] == "user":
        if isinstance(content, str):
            text = _shorten(content)
            if text:
                out.append(f"user: {text}")
        elif isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_result":
                    out.append(f"  result: {_shorten(_text_of(block.get('content')))}")
                elif block.get("type") == "text":
                    text = _shorten(block.get("text", ""))
                    if text:
                        out.append(f"user: {text}")
        return out

    for block in content if isinstance(content, list) else []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            text = _shorten(block.get("text", ""))
            if text:
                out.append(f"claude: {text}")
        elif block.get("type") == "tool_use":
            tool_input = block.get("input")
            detail = ""
            if isinstance(tool_input, dict):
                detail = next(
                    (str(tool_input[k]) for k in ("command", "file_path", "pattern", "url", "description")
                     if tool_input.get(k)),
                    json.dumps(tool_input),
                )
            out.append(f"  tool {block.get('name', '?')}: {_shorten(detail)}")
    return out


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(prog="why", usage=USAGE, description="Show the agent session behind a line of code.")
    parser.add_argument("target", nargs="?", help="<file>:<line>")
    parser.add_argument("--lines", default="40", metavar="N", help="transcript entries to show (default 40)")
    args = parser.parse_args(argv)

    if args.target is None:
        print(USAGE)
        return 0

    try:
        lines = int(args.lines)
    except (TypeError, ValueError):
        return _fail("--lines must be a positive integer")
    if lines <= 0:
        return _fail("--lines must be a positive integer")

    parsed = _parse_target(args.target)
    if parsed is None:
        return _fail(f"invalid target {args.target!r}; expected <file>:<line>")
    file_part, line = parsed

    file_path = Path(file_part)
    if not file_path.is_absolute():
        file_path = Path.cwd() / file_path
    file_path = file_path.resolve()
    if not file_path.is_file():
        return _fail(f"file not found: {file_part}")

    try:
        top = _git(file_path.parent, "rev-parse", "--show-toplevel")
    except OSError as exc:
        return _fail(f"could not run git: {exc}")
    if top.returncode != 0:
        return _fail(f"{file_part} is not inside a git repository")
    repo = Path(top.stdout.strip()).resolve()

    try:
        rel = file_path.relative_to(repo)
    except ValueError:
        return _fail(f"{file_part} is not inside the repository at {repo}")

    tracked = _git(repo, "ls-files", "--error-unmatch", "--", str(rel))
    if tracked.returncode != 0:
        return _fail(f"{file_part} is not tracked by git")

    blame = _git(repo, "blame", "-w", "-M", "-C", "-L", f"{line},{line}", "--porcelain", "--", str(rel))
    if blame.returncode != 0:
        return _fail(f"line {line} is out of range for {file_part}")

    first = blame.stdout.splitlines()[0] if blame.stdout else ""
    commit = first.split(" ", 1)[0] if first else ""
    if not commit:
        return _fail(f"could not blame {file_part}:{line}")

    if set(commit) == {"0"}:
        print(f"{file_part}:{line} is not committed yet")
        return 0

    info = _parse_porcelain(blame.stdout)
    author = info.get("author", "unknown")
    date = _format_date(info)

    session_id = _trailer(repo, commit, "Session-Id")
    if session_id is None:
        print(f"human commit by {author}")
        print(f"commit: {commit}")
        return 0

    model = _trailer(repo, commit, "Agent-Model") or "unknown"

    print(f"commit: {commit}")
    print(f"author: {author}")
    print(f"date: {date}")
    print(f"model: {model}")
    print(f"session: {session_id}")

    _print_transcript(repo, session_id, lines)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
