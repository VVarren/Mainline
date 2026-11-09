"""Provenance trailers and transcript storage for agent commits."""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from . import store

_SAFE_VALUE = re.compile(r"[A-Za-z0-9._:@/+-]+")
_TESTS_VALUES = ("passed", "failed", "not_run")
_FORBIDDEN_TRAILERS = {"session-id", "agent-model", "tests"}


@dataclass
class Provenance:
    """Metadata describing the agent session behind a commit."""

    model: str
    session_id: str
    prompt: str | None = None
    tests: str | None = None
    transcript: str | None = None

    def __post_init__(self) -> None:
        for name in ("model", "session_id"):
            value = getattr(self, name)
            if not isinstance(value, str) or _SAFE_VALUE.fullmatch(value) is None:
                raise ValueError(f"invalid {name}: {value!r}")
        if self.tests is not None and self.tests not in _TESTS_VALUES:
            raise ValueError(f"invalid tests value: {self.tests!r}")
        for name in ("prompt", "transcript"):
            value = getattr(self, name)
            if value is not None and not isinstance(value, str):
                raise ValueError(f"invalid {name}: {value!r}")


def _interpret_trailers(args: list[str], message: str) -> str:
    proc = subprocess.run(
        ["git", "interpret-trailers", *args],
        input=message,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if proc.returncode != 0:
        detail = proc.stderr.strip() or "git interpret-trailers failed"
        raise ValueError(detail)
    return proc.stdout


def _existing_trailer_keys(message: str) -> set[str]:
    parsed = _interpret_trailers(["--parse"], message)
    keys: set[str] = set()
    for line in parsed.splitlines():
        if not line.strip():
            continue
        key, sep, _ = line.partition(":")
        if sep:
            keys.add(key.strip().lower())
    return keys


def with_trailers(message: str, prov: Provenance) -> str:
    """Return ``message`` with provenance trailers appended."""
    if _existing_trailer_keys(message) & _FORBIDDEN_TRAILERS:
        raise ValueError("message already contains provenance trailers")

    args = [
        "--trailer",
        f"Session-Id: {prov.session_id}",
        "--trailer",
        f"Agent-Model: {prov.model}",
    ]
    if prov.tests is not None:
        args += ["--trailer", f"Tests: {prov.tests}"]
    return _interpret_trailers(args, message)


def save_provenance(db: str | Path, prov: Provenance) -> bool:
    """Store the prompt and/or transcript for ``prov``, if any."""
    if prov.prompt is None and prov.transcript is None:
        return False

    parts: list[str] = []
    if prov.prompt is not None:
        parts.append(
            json.dumps(
                {
                    "type": "user",
                    "message": {"role": "user", "content": prov.prompt},
                }
            )
        )
    text = "\n".join(parts)
    if prov.transcript is not None:
        text = f"{text}\n{prov.transcript}" if text else prov.transcript

    conn = store.open_store(db)
    try:
        store.save_session(conn, prov.session_id, text)
    finally:
        conn.close()
    return True
