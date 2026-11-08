"""The ``agentcommit`` command line interface."""

from __future__ import annotations

import argparse
import json
import shlex
import subprocess
import sys
from pathlib import Path

_HOOKS = (
    ("PreToolUse", "agentcommit.hook_trailers"),
    ("PostToolUse", "agentcommit.hook_save"),
)

_IGNORE_LINES = {".agentcommit/", ".agentcommit", "/.agentcommit/", "/.agentcommit"}


def _fail(message: str) -> int:
    print(f"agentcommit: {message}", file=sys.stderr)
    return 1


def _git_toplevel(path: Path) -> Path | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
        )
    except OSError:
        return None
    if result.returncode != 0:
        return None
    return Path(result.stdout.strip()).resolve()


def _hook_command(module: str) -> str:
    return f"{shlex.quote(sys.executable)} -m {module}"


def _has_handler(groups: list, module: str) -> bool:
    for group in groups:
        if not isinstance(group, dict):
            continue
        handlers = group.get("hooks", [])
        if not isinstance(handlers, list):
            continue
        for handler in handlers:
            if isinstance(handler, dict) and module in str(handler.get("command", "")):
                return True
    return False


def _merge_hooks(settings: dict) -> dict:
    hooks = settings.get("hooks")
    if hooks is None:
        hooks = {}
        settings["hooks"] = hooks
    if not isinstance(hooks, dict):
        raise ValueError("'hooks' must be an object")
    for event, groups in hooks.items():
        if not isinstance(groups, list):
            raise ValueError(f"hooks.{event} must be a list")

    for event, module in _HOOKS:
        groups = hooks.setdefault(event, [])
        if _has_handler(groups, module):
            continue
        groups.append(
            {
                "matcher": "Bash",
                "hooks": [{"type": "command", "command": _hook_command(module)}],
            }
        )
    return settings


def _gitignore_content(repo: Path) -> str:
    path = repo / ".gitignore"
    if path.exists():
        content = path.read_text()
    else:
        content = ""
    if any(line.strip() in _IGNORE_LINES for line in content.splitlines()):
        return content
    if content and not content.endswith("\n"):
        content += "\n"
    return content + ".agentcommit/\n"


def _install(repo_arg: str | None, dry_run: bool) -> int:
    if repo_arg is not None:
        repo = Path(repo_arg).expanduser().resolve()
        if not repo.is_dir():
            return _fail(f"repository not found: {repo_arg}")
        if _git_toplevel(repo) is None:
            return _fail(f"not a git repository: {repo_arg}")
    else:
        repo = _git_toplevel(Path.cwd())
        if repo is None:
            return _fail("not inside a git repository")

    settings_file = repo / ".claude" / "settings.json"
    if settings_file.exists():
        try:
            settings = json.loads(settings_file.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            return _fail(f"could not read {settings_file}: {exc}")
        if not isinstance(settings, dict):
            return _fail(f"{settings_file} must contain a JSON object")
    else:
        settings = {}

    try:
        settings = _merge_hooks(settings)
    except ValueError as exc:
        return _fail(f"invalid settings: {exc}")

    gitignore = _gitignore_content(repo)
    rendered = json.dumps(settings, indent=2) + "\n"

    if dry_run:
        print(rendered, end="")
        return 0

    try:
        settings_file.parent.mkdir(parents=True, exist_ok=True)
        settings_file.write_text(rendered)
        (repo / ".gitignore").write_text(gitignore)
    except OSError as exc:
        return _fail(f"could not write settings: {exc}")

    print(f"Installed agentcommit hooks in {settings_file}")
    return 0


def _serve(
    repos_root: str,
    db: str,
    repos: list[str],
    host: str,
    port: int,
) -> int:
    from . import upstream as upstream_sync
    from .server import create_app

    for value in repos:
        if "=" not in value:
            return _fail(f"invalid --repo value (expected NAME=URL): {value!r}")
        name, url = value.split("=", 1)
        try:
            upstream_sync.ensure_mirror(repos_root, name, url)
        except (ValueError, upstream_sync.UpstreamError) as exc:
            return _fail(str(exc))

    app = create_app(repos_root, db, upstream=bool(repos))

    import uvicorn

    uvicorn.run(app, host=host, port=port)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agentcommit", description="Trace code lines back to agent sessions.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    install_parser = subparsers.add_parser("install", help="install Claude Code hooks in a repository")
    install_parser.add_argument("--repo", help="repository root (defaults to the current git toplevel)")
    install_parser.add_argument("--dry-run", action="store_true", help="print settings without writing")

    serve_parser = subparsers.add_parser("serve", help="run the commit API server")
    serve_parser.add_argument("--repos-root", required=True, help="directory containing bare repositories")
    serve_parser.add_argument("--db", required=True, help="provenance database path")
    serve_parser.add_argument(
        "--repo", action="append", default=[], metavar="NAME=URL", help="mirror an upstream repository"
    )
    serve_parser.add_argument("--host", default="127.0.0.1")
    serve_parser.add_argument("--port", type=int, default=8000)

    args = parser.parse_args(argv)
    if args.command == "install":
        return _install(args.repo, args.dry_run)
    if args.command == "serve":
        return _serve(args.repos_root, args.db, args.repo, args.host, args.port)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
