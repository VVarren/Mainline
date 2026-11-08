"""The ``agentcommit`` command line interface."""

from __future__ import annotations

import argparse
import json
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

_REPO_NAME = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]*")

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


def _parse_ttl(value: str) -> int:
    text = value if isinstance(value, str) else ""
    if text.isdigit():
        seconds = int(text)
    elif len(text) > 1 and text[-1] in "smhd" and text[:-1].isdigit():
        multiplier = {"s": 1, "m": 60, "h": 3600, "d": 86400}[text[-1]]
        seconds = int(text[:-1]) * multiplier
    else:
        raise ValueError(f"invalid --ttl value: {value!r}")
    if seconds <= 0:
        raise ValueError(f"invalid --ttl value: {value!r}")
    return seconds


def _token_create(args) -> int:
    from . import tokens

    try:
        ttl = _parse_ttl(args.ttl)
    except ValueError as exc:
        return _fail(str(exc))

    branches = args.branch if args.branch else ["agent/*"]
    paths = args.path if args.path else []
    try:
        token, token_string = tokens.create_token(
            args.db,
            repo=args.repo,
            branches=branches,
            paths=paths,
            actions=args.action,
            session_id=args.session,
            label=args.label,
            ttl_seconds=ttl,
        )
    except ValueError as exc:
        return _fail(str(exc))

    print(token_string)
    print(f"id {token.id} expires {token.expires_at.isoformat()}", file=sys.stderr)
    return 0


def _token_list(args) -> int:
    from . import tokens

    for token in tokens.list_tokens(args.db):
        paths = ",".join(token.paths) if token.paths else "*"
        line = (
            f"{token.id} repo={token.repo}"
            f" actions={','.join(token.actions)}"
            f" branches={','.join(token.branches)}"
            f" paths={paths}"
            f" session={token.session_id or '-'}"
            f" expires={token.expires_at.isoformat()}"
        )
        if token.revoked_at is not None:
            line += " revoked"
        print(line)
    return 0


def _token_revoke(args) -> int:
    from . import tokens

    if not tokens.revoke_token(args.db, args.id):
        return _fail(f"unknown or already revoked token: {args.id}")
    print(f"revoked {args.id}")
    return 0


def _audit(args) -> int:
    from . import audit

    try:
        entries = audit.recent(
            args.db, args.limit, token_id=args.token_id, repo=args.repo
        )
    except ValueError as exc:
        return _fail(str(exc))

    for entry in entries:
        print(
            f"{entry['ts']} {entry['status']} {entry['method']} {entry['path']}"
            f" repo={entry['repo'] or '-'}"
            f" token={entry['token_id'] or '-'}"
            f" session={entry['session_id'] or '-'}"
        )
    return 0


def _queue_simulate(args) -> int:
    from .simulate import simulate

    try:
        changes = int(args.changes)
        batch_sizes = [int(part) for part in args.batch_sizes.split(",")]
        bad_rate = float(args.bad_rate)
        flake_rate = float(args.flake_rate)
        seed = int(args.seed)
        ci_minutes = float(args.ci_minutes)
        results = [
            simulate(changes, batch, bad_rate, flake_rate, seed, ci_minutes)
            for batch in batch_sizes
        ]
    except ValueError as exc:
        return _fail(str(exc))

    print("batch ci_runs merged rejected flaky minutes changes/hour")
    for result in results:
        minutes = result["total_minutes"]
        if float(minutes).is_integer():
            minutes_text = str(int(minutes))
        else:
            minutes_text = str(minutes)
        print(
            f"{result['batch_size']} {result['ci_runs']} {result['merged']}"
            f" {result['rejected']} {result['flaky']} {minutes_text}"
            f" {result['changes_per_hour']:.1f}"
        )
    return 0


def _serve(
    repos_root: str,
    db: str,
    repos: list[str],
    host: str,
    port: int,
    no_auth: bool = False,
    enforce_leases: bool = False,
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

    app = create_app(
        repos_root,
        db,
        upstream=bool(repos),
        require_auth=not no_auth,
        audit=not no_auth,
        enforce_leases=enforce_leases,
    )

    import uvicorn

    uvicorn.run(app, host=host, port=port)
    return 0


def _int_arg(value, name: str, minimum: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"invalid {name}: {value!r}") from None
    if number < minimum:
        raise ValueError(f"invalid {name}: {value!r}")
    return number


def _queue_repo(repos_root: str, repo: str) -> Path | None:
    if _REPO_NAME.fullmatch(repo) is None:
        _fail(f"invalid repository name: {repo!r}")
        return None
    path = Path(repos_root) / f"{repo}.git"
    if not path.is_dir():
        _fail(f"repository not found: {repo}")
        return None
    return path


def _summary_line(summary: dict) -> str:
    line = (
        f"processed={summary['processed']}"
        f" merged={len(summary['merged'])}"
        f" rejected={len(summary['rejected'])}"
        f" flaky={len(summary['flaky'])}"
        f" requeued={len(summary['requeued'])}"
        f" ci_runs={summary['ci_runs']}"
        f" main={summary['main'] or '-'}"
    )
    if "pushed" in summary:
        line += " pushed=yes" if summary["pushed"] else " pushed=no"
        if summary.get("push_error"):
            error = " ".join(str(summary["push_error"]).split())
            line += f" push_error={error}"
    return line


def _queue_run(args) -> int:
    from . import mergequeue
    from .ci import CommandCI
    from .queuerunner import process_batch

    repo_path = _queue_repo(args.repos_root, args.repo)
    if repo_path is None:
        return 1
    try:
        batch_size = _int_arg(args.batch_size, "--batch-size", 1)
        interval = _int_arg(args.interval, "--interval", 1)
        ci_timeout = _int_arg(args.ci_timeout, "--ci-timeout", 1)
        ci = CommandCI(args.ci_command, timeout=ci_timeout)
    except ValueError as exc:
        return _fail(str(exc))

    if args.push_main:
        from . import upstream as upstream_sync

        if not upstream_sync.has_origin(repo_path):
            return _fail("repository has no origin remote")

    requeued = mergequeue.requeue_testing(args.db, args.repo)
    if requeued > 0:
        print(f"requeued {requeued} stuck entries", file=sys.stderr)

    if not args.loop:
        summary = process_batch(
            repo_path,
            args.db,
            args.repo,
            ci,
            batch_size=batch_size,
            push_main=args.push_main,
        )
        print(_summary_line(summary))
        return 0

    while True:
        try:
            summary = process_batch(
                repo_path,
                args.db,
                args.repo,
                ci,
                batch_size=batch_size,
                push_main=args.push_main,
            )
            if summary["processed"] > 0:
                print(_summary_line(summary))
            else:
                time.sleep(interval)
        except KeyboardInterrupt:
            return 0


def _queue_rollback(args) -> int:
    from .ci import CommandCI
    from .rollback import rollback

    repo_path = _queue_repo(args.repos_root, args.repo)
    if repo_path is None:
        return 1
    try:
        ci_timeout = _int_arg(args.ci_timeout, "--ci-timeout", 1)
        window = _int_arg(args.window, "--window", 1)
        ci = CommandCI(args.ci_command, timeout=ci_timeout)
    except ValueError as exc:
        return _fail(str(exc))

    result = rollback(repo_path, args.db, args.repo, ci, window=window)
    print(
        f"status={result['status']}"
        f" entry={result['entry'] or '-'}"
        f" revert={result['revert_sha'] or '-'}"
        f" ci_runs={result['ci_runs']}"
    )
    return 0 if result["status"] in ("ok", "reverted") else 2


def _review_sweep(args) -> int:
    from .review import sweep

    repo_path = _queue_repo(args.repos_root, args.repo)
    if repo_path is None:
        return 1
    try:
        branches = sweep(repo_path, args.db, args.repo)
    except ValueError as exc:
        return _fail(str(exc))
    for branch in branches:
        print(f"queued {branch}")
    return 0


def _mount(args) -> int:
    from . import fusemount
    from .lazyfs import LazyTree
    from .objcache import LayeredCache, ObjectCache
    from .objclient import LocalSource, ObjectStore

    import httpx

    if _REPO_NAME.fullmatch(args.repo) is None:
        return _fail(f"invalid repository name: {args.repo!r}")
    if (args.server is None) == (args.repos_root is None):
        return _fail("exactly one of --server or --repos-root is required")

    mountpoint = Path(args.mountpoint).expanduser()
    if not mountpoint.is_dir():
        return _fail(f"mountpoint is not a directory: {args.mountpoint}")
    try:
        if any(mountpoint.iterdir()):
            return _fail(f"mountpoint is not empty: {args.mountpoint}")
    except OSError as exc:
        return _fail(f"could not inspect mountpoint: {exc}")

    if args.repos_root is not None:
        repo_path = Path(args.repos_root).expanduser() / f"{args.repo}.git"
        if not repo_path.is_dir():
            return _fail(f"repository not found: {args.repo}")
        source = LocalSource(repo_path)
    else:
        token = None
        if args.token_file is not None:
            try:
                token = Path(args.token_file).expanduser().read_text().strip()
            except OSError as exc:
                return _fail(f"could not read token file: {exc}")
        from . import objclient

        source = objclient.HttpSource(args.server, args.repo, token=token)

    cache_dir = (
        Path(args.cache_dir).expanduser()
        if args.cache_dir
        else Path.home() / ".cache" / "agentcommit" / "objects"
    )
    shared = (
        ObjectCache(Path(args.shared_cache).expanduser())
        if args.shared_cache
        else None
    )
    cache = LayeredCache(ObjectCache(cache_dir), shared)

    try:
        tree = LazyTree(ObjectStore(source, cache), args.rev)
    except KeyError:
        return _fail(f"unknown revision: {args.rev}")
    except PermissionError:
        return _fail("permission denied; check the token supplied via --token-file")
    except httpx.HTTPError as exc:
        return _fail(f"could not reach the server: {exc}")
    except (RuntimeError, OSError) as exc:
        return _fail(f"could not reach the server: {exc}")

    try:
        fusemount.mount(tree, mountpoint)
    except fusemount.FuseUnavailable as exc:
        return _fail(str(exc))
    return 0


def _bench(args) -> int:
    from .bench import compare

    repo_path = _queue_repo(args.repos_root, args.repo)
    if repo_path is None:
        return 1
    try:
        result = compare(repo_path, args.rev, args.file)
    except FileNotFoundError as exc:
        return _fail(f"file not found: {exc}")
    except KeyError:
        return _fail(f"unknown revision: {args.rev}")
    except ValueError as exc:
        return _fail(str(exc))
    except RuntimeError as exc:
        return _fail(str(exc))
    except OSError as exc:
        return _fail(str(exc))

    clone = result["clone"]
    lazy = result["lazy"]
    print("method seconds bytes objects")
    print(f"clone {clone['seconds']:.3f} {clone['bytes_on_disk']} -")
    print(
        f"lazy {lazy['all_files_seconds']:.3f} "
        f"{lazy['bytes_fetched']} {lazy['objects_fetched']}"
    )
    print(f"first-file {lazy['first_file_seconds']:.3f}")
    print(f"repo-bytes {result['repo_bytes']}")
    return 0


def _push_retry(args) -> int:
    from .pushretry import retry

    repo_path = _queue_repo(args.repos_root, args.repo)
    if repo_path is None:
        return 1

    failed = False
    for result in retry(repo_path, args.db, args.repo):
        if result["status"] == "pushed":
            print(f"pushed {result['branch']}")
        elif result["status"] == "gone":
            print(f"gone {result['branch']}")
        else:
            print(f"failed {result['branch']}: {result['error']}")
            failed = True
    return 2 if failed else 0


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
    serve_parser.add_argument(
        "--no-auth", action="store_true", help="disable authentication and audit logging"
    )
    serve_parser.add_argument(
        "--enforce-leases",
        action="store_true",
        help="refuse commits that conflict with another holder's write lease",
    )

    token_parser = subparsers.add_parser("token", help="manage API tokens")
    token_sub = token_parser.add_subparsers(dest="token_command", required=True)

    token_create = token_sub.add_parser("create", help="create a token")
    token_create.add_argument("--db", required=True)
    token_create.add_argument("--repo", required=True)
    token_create.add_argument("--action", action="append", required=True)
    token_create.add_argument("--branch", action="append")
    token_create.add_argument("--path", action="append")
    token_create.add_argument("--session")
    token_create.add_argument("--label")
    token_create.add_argument("--ttl", default="1h")

    token_list = token_sub.add_parser("list", help="list tokens")
    token_list.add_argument("--db", required=True)

    token_revoke = token_sub.add_parser("revoke", help="revoke a token")
    token_revoke.add_argument("--db", required=True)
    token_revoke.add_argument("id", metavar="ID")

    audit_parser = subparsers.add_parser("audit", help="show recent audit entries")
    audit_parser.add_argument("--db", required=True)
    audit_parser.add_argument("--limit", type=int, default=50)
    audit_parser.add_argument("--repo")
    audit_parser.add_argument("--token", dest="token_id")

    queue_parser = subparsers.add_parser("queue", help="inspect and simulate the merge queue")
    queue_sub = queue_parser.add_subparsers(dest="queue_command", required=True)

    queue_simulate = queue_sub.add_parser("simulate", help="simulate batch size impact on CI")
    queue_simulate.add_argument("--changes", default="100")
    queue_simulate.add_argument("--batch-sizes", default="1,2,4,8,16")
    queue_simulate.add_argument("--bad-rate", default="0.05")
    queue_simulate.add_argument("--flake-rate", default="0.01")
    queue_simulate.add_argument("--seed", default="0")
    queue_simulate.add_argument("--ci-minutes", default="10")

    queue_run = queue_sub.add_parser("run", help="process one batch from the queue")
    queue_run.add_argument("--repos-root", required=True)
    queue_run.add_argument("--db", required=True)
    queue_run.add_argument("--repo", required=True)
    queue_run.add_argument("--ci-command", required=True)
    queue_run.add_argument("--batch-size", default="8")
    queue_run.add_argument("--loop", action="store_true")
    queue_run.add_argument("--interval", default="30")
    queue_run.add_argument("--ci-timeout", default="600")
    queue_run.add_argument("--push-main", action="store_true")

    queue_rollback = queue_sub.add_parser("rollback", help="revert the queue merge that broke main")
    queue_rollback.add_argument("--repos-root", required=True)
    queue_rollback.add_argument("--db", required=True)
    queue_rollback.add_argument("--repo", required=True)
    queue_rollback.add_argument("--ci-command", required=True)
    queue_rollback.add_argument("--window", default="10")
    queue_rollback.add_argument("--ci-timeout", default="600")

    mount_parser = subparsers.add_parser(
        "mount", help="mount a revision as a read-only folder", allow_abbrev=False
    )
    mount_parser.add_argument("--server")
    mount_parser.add_argument("--repos-root")
    mount_parser.add_argument("--repo", required=True)
    mount_parser.add_argument("--rev", required=True)
    mount_parser.add_argument("--mountpoint", required=True)
    mount_parser.add_argument("--cache-dir")
    mount_parser.add_argument("--shared-cache")
    mount_parser.add_argument("--token-file")

    bench_parser = subparsers.add_parser("bench", help="compare a full clone with lazy reads")
    bench_parser.add_argument("--repos-root", required=True)
    bench_parser.add_argument("--repo", required=True)
    bench_parser.add_argument("--rev", default="main")
    bench_parser.add_argument("--file", action="append", required=True)

    push_retry = subparsers.add_parser("push-retry", help="retry failed agent branch pushes")
    push_retry.add_argument("--repos-root", required=True)
    push_retry.add_argument("--db", required=True)
    push_retry.add_argument("--repo", required=True)

    review_parser = subparsers.add_parser("review", help="review agent branches")
    review_sub = review_parser.add_subparsers(dest="review_command", required=True)

    review_sweep = review_sub.add_parser("sweep", help="queue auto-approvable changes")
    review_sweep.add_argument("--repos-root", required=True)
    review_sweep.add_argument("--db", required=True)
    review_sweep.add_argument("--repo", required=True)

    args = parser.parse_args(argv)
    if args.command == "install":
        return _install(args.repo, args.dry_run)
    if args.command == "serve":
        return _serve(
            args.repos_root,
            args.db,
            args.repo,
            args.host,
            args.port,
            args.no_auth,
            args.enforce_leases,
        )
    if args.command == "token":
        if args.token_command == "create":
            return _token_create(args)
        if args.token_command == "list":
            return _token_list(args)
        if args.token_command == "revoke":
            return _token_revoke(args)
    if args.command == "audit":
        return _audit(args)
    if args.command == "queue":
        if args.queue_command == "simulate":
            return _queue_simulate(args)
        if args.queue_command == "run":
            return _queue_run(args)
        if args.queue_command == "rollback":
            return _queue_rollback(args)
    if args.command == "mount":
        return _mount(args)
    if args.command == "bench":
        return _bench(args)
    if args.command == "push-retry":
        return _push_retry(args)
    if args.command == "review":
        if args.review_command == "sweep":
            return _review_sweep(args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
