"""Claude Code PostToolUse hook that saves session transcripts.

After a ``git commit`` runs, the hook copies the session transcript into the
local provenance database. It never blocks Claude: all failures are swallowed
and the process always exits 0 with no stdout.
"""

from __future__ import annotations

import json
import os
import sys

from .hook_trailers import is_git_commit
from .store import db_path, open_store, save_session


def main() -> int:
    """Read PostToolUse JSON from stdin and save the transcript if needed."""
    try:
        payload = json.loads(sys.stdin.read())
        if not isinstance(payload, dict):
            return 0
        if payload.get("tool_name") != "Bash":
            return 0

        tool_input = payload.get("tool_input")
        if not isinstance(tool_input, dict):
            return 0
        command = tool_input.get("command")
        if not isinstance(command, str) or not is_git_commit(command):
            return 0

        session_id = payload.get("session_id")
        transcript_path = payload.get("transcript_path")
        if not isinstance(session_id, str) or not isinstance(transcript_path, str):
            return 0

        cwd = payload.get("cwd")
        if not isinstance(cwd, str) or not cwd:
            cwd = os.getcwd()

        with open(transcript_path, encoding="utf-8", errors="replace") as fh:
            transcript = fh.read()

        store = open_store(db_path(cwd))
        try:
            save_session(store, session_id, transcript)
        finally:
            store.close()
    except Exception as exc:  # noqa: BLE001 - the hook must never block Claude
        print(f"agentcommit: {exc}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
