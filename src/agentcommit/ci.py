"""Run tests for a commit, with fake and command-backed runners."""

from __future__ import annotations

import random
import shlex
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path


@dataclass
class CIResult:
    """Outcome of running CI for one commit."""

    passed: bool
    log: str
    duration: float


class FakeCI:
    """Deterministic in-process runner for tests and the simulator."""

    def __init__(self, fails=None, flake_rate: float = 0.0, seed: int = 0, duration: float = 1.0):
        if isinstance(flake_rate, bool) or not isinstance(flake_rate, (int, float)):
            raise ValueError("flake_rate must be a number between 0 and 1")
        if not 0 <= flake_rate <= 1:
            raise ValueError("flake_rate must be a number between 0 and 1")
        self.fails = fails
        self.flake_rate = flake_rate
        self.duration = duration
        self._rng = random.Random(seed)
        self.runs: list[dict] = []

    def run(self, repo, sha, *, changes=()) -> CIResult:
        """Record the call and report a deterministic pass or failure."""
        changes = tuple(changes)
        self.runs.append({"repo": repo, "sha": sha, "changes": changes})
        flake = self._rng.random() < self.flake_rate
        failed = bool(self.fails and self.fails(changes))
        if failed:
            return CIResult(False, "FAIL", self.duration)
        if flake:
            return CIResult(False, "FAIL (flaky)", self.duration)
        return CIResult(True, "PASS", self.duration)


class CommandCI:
    """Run a command in a temporary detached worktree of the given commit."""

    def __init__(self, command: str, timeout: float = 600):
        argv = shlex.split(command) if isinstance(command, str) else []
        if not argv:
            raise ValueError("command must not be empty")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
            raise ValueError("timeout must be a positive number")
        self.command = command
        self.argv = argv
        self.timeout = timeout

    def run(self, repo, sha, *, changes=()) -> CIResult:
        """Run the command against ``sha`` and clean up the worktree."""
        start = time.monotonic()
        tmp = Path(tempfile.mkdtemp(prefix="agentcommit-ci-"))
        worktree = tmp / "wt"
        try:
            added = subprocess.run(
                ["git", "-C", str(repo), "worktree", "add", "--detach", str(worktree), sha],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            if added.returncode != 0:
                log = added.stderr.strip() or added.stdout.strip() or "git worktree add failed"
                return CIResult(False, log, time.monotonic() - start)

            try:
                proc = subprocess.run(
                    self.argv,
                    cwd=str(worktree),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=self.timeout,
                )
            except subprocess.TimeoutExpired:
                log = f"Command timed out after {self.timeout}s"
                return CIResult(False, log, time.monotonic() - start)
            except OSError as exc:
                return CIResult(False, f"Failed to start command: {exc}", time.monotonic() - start)

            log = "\n".join(proc.stdout.splitlines()[-200:])
            return CIResult(proc.returncode == 0, log, time.monotonic() - start)
        finally:
            subprocess.run(
                ["git", "-C", str(repo), "worktree", "remove", "--force", str(worktree)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            shutil.rmtree(tmp, ignore_errors=True)
            subprocess.run(
                ["git", "-C", str(repo), "worktree", "prune"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
