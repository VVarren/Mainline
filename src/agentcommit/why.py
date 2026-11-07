"""Minimal ``why`` command.

Task 04 replaces this with real provenance lookup. For now it only prints
usage and exits successfully.
"""

from __future__ import annotations

import sys

USAGE = "usage: why <file>:<line>"


def main(argv: list[str] | None = None) -> int:
    """Print usage and return exit code 0."""
    if argv is None:
        argv = sys.argv[1:]
    print(USAGE)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
