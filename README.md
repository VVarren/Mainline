# Mainline

Source control for AI coding agents, with provenance built in.

Mainline records which agent session wrote each commit, so `why <file>:<line>` can show the conversation behind any line of code. On top of that, it runs a commit server that agents can use without cloning: scoped tokens, file leases, a merge queue that finds bad changes by bisection, a review page sorted by risk, and a lazy read-only checkout.

It's inspired by Anthropic's write-up on redesigning source control for agents (Scion and Antique), and builds a small, open version of those ideas.

## Why

Agents now write a large share of the code, and plain git wasn't built for that:

- `git log` shows a commit message, but not the prompt, session or reasoning that produced the change.
- Agents on many machines each need a full clone, and they collide when they push.
- Reviewers can't keep up with dozens of agent changes a day, and can't see why a change was made.

Mainline keeps git as the storage format and GitHub as the source of truth, and adds the missing pieces around it.

## What it does

**Provenance and `why`**
- Claude Code hooks add `Session-Id` and `Agent-Model` trailers to every commit an agent makes, and save the session transcript locally in `.mainline/` (never committed).
- `why src/app.py:42` runs `git blame`, finds the commit's session, and prints the conversation that led to that line. Lines written by people show as human commits.

**Commit server** (`mainline serve`)
- Agents commit through an HTTP API instead of cloning: send write/delete operations against a base commit, get a commit back.
- If the base is stale, the server merges on its own (`git merge-tree`), and only returns a conflict when the merge really fails.
- Branches move with compare-and-swap, so concurrent agents can't overwrite each other.
- Agents can only commit to `agent/*` branches. `Idempotency-Key` makes retries safe.
- Read endpoints: tree, file, diff, refs, and raw objects by hash.
- Optional sync with GitHub: mirror a remote, fetch before each commit, push agent branches back.

**Scoped access**
- Short-lived API tokens limited by repo, branch pattern, path prefix and action (`read`, `commit`, `review`). Only a hash of each token is stored.
- A token can be bound to a session, which makes the `Session-Id` on its commits a checked fact instead of the agent's claim.
- Every request is written to an audit log (never tokens, bodies or transcripts).

**Leases and conflict prediction**
- Agents can take read or write leases on files and folders. Leases expire on their own, so a crashed agent doesn't block anyone for long.
- `POST /check` tells an agent who is working on a path before it starts.
- Commits warn when they touch someone else's leased path, or files another agent branch is also changing. With `--enforce-leases`, conflicting commits are refused with `423 Locked`.

**Merge queue**
- Agent branches are queued, merged together into one candidate, and tested with one CI run.
- If CI fails, the queue bisects the batch to find the bad changes, retries once to catch flaky tests, and lands the rest. The commit that lands is exactly the commit that passed CI.
- `mainline queue rollback` finds the queue merge that broke `main` and reverts it.
- `mainline queue simulate` shows how batch size changes CI runs and throughput.
- With `--push-main`, the queue pushes the tested `main` to GitHub. It's a plain push, never forced. If GitHub's `main` moved, the batch goes back in the queue.

**Review page** (`/review/<repo>`)
- An inbox of agent branches sorted by risk (0–100), with the reasons: sensitive paths, size, missing tests, failed tests reported by the agent, earlier rejections, and overlap with other branches.
- A detail page with commits, diff, the agent's transcripts, and a Claude summary that flags where the agent's description doesn't match the diff.
- Approvals are tied to the exact commit. Paths under `billing/` need two approvals. Once a branch has enough, it goes into the merge queue.
- `mainline review sweep` auto-approves docs-only changes that report passing tests.

**Lazy checkout**
- `mainline mount` mounts any commit as a read-only folder that downloads only the files you open. Objects are checked against their hash and cached on disk.
- `mainline bench` compares this with a full clone.

## Install

Mainline isn't on PyPI yet. You'll need Python 3.11 or newer, git 2.40 or newer, and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/VVarren/Mainline.git
cd Mainline
uv sync
```

For `mainline mount`, install the optional FUSE extra (`uv sync --extra fuse`). On macOS you also need [macFUSE](https://macfuse.github.io/); on Linux, libfuse.

## Quick start: provenance for Claude Code

Run this inside the repository where you use Claude Code:

```bash
mainline install            # adds the hooks to .claude/settings.json and ignores .mainline/
```

Commits Claude Code makes from then on carry `Session-Id` and `Agent-Model` trailers. Set `MAINLINE_MODEL` (for example in the `env` block of `.claude/settings.json`) to record the model name. Then:

```bash
why src/app.py:42           # who wrote this line, and the conversation behind it
why src/app.py:42 --lines 80
```

## Quick start: the commit server

```bash
# A folder of bare repos, mirrored from GitHub
mainline serve --repos-root ./repos --db ./data/server.db \
  --repo myapp=https://github.com/you/myapp.git

# In another terminal: a token for one agent (printed once)
mainline token create --db ./data/server.db --repo myapp \
  --action read --action commit --branch 'agent/*' --ttl 1h
```

`mainline serve` listens on `127.0.0.1:8000` and requires a token by default (`--no-auth` turns auth and audit logging off for local testing). An agent then commits like this:

```bash
curl -s http://127.0.0.1:8000/repos/myapp/changes \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"branch": "agent/fix-login", "base": "<sha of main>",
       "ops": [{"write": "src/login.py", "content": "..."}],
       "message": "Fix login redirect",
       "provenance": {"model": "claude-opus-5-5", "session_id": "<session id>", "tests": "passed"}}'
```

Other commands:

| Command | What it does |
|---|---|
| `mainline token list` / `revoke` | Manage tokens |
| `mainline audit` | Show recent requests |
| `mainline queue run --ci-command "uv run pytest" [--loop] [--push-main]` | Process the merge queue |
| `mainline queue rollback --ci-command "..."` | Revert the queue merge that broke `main` |
| `mainline queue simulate` | Table of CI runs and throughput by batch size |
| `mainline review sweep` | Auto-approve and queue docs-only changes |
| `mainline push-retry` | Retry agent-branch pushes that failed |
| `mainline mount --repos-root ./repos --repo myapp --rev main --mountpoint ./mnt` | Mount a commit read-only |
| `mainline bench --repos-root ./repos --repo myapp --file src/app.py` | Lazy reads vs. a full clone |

Run any command with `--help` for all options. The FastAPI app also serves interactive API docs at `/docs`.

## Configuration

| Variable | Purpose |
|---|---|
| `MAINLINE_DB` | Where `why` and the hooks keep transcripts (default: `.mainline/provenance.db` in the repo) |
| `MAINLINE_MODEL` | Model name recorded in the `Agent-Model` trailer |
| `ANTHROPIC_API_KEY` | Claude summaries on the review page (or an `ant auth login` profile) |

## Current limits

- The review page's Claude summaries require a reviewer configured in Python via `create_app(reviewer=ClaudeReviewer())`. `mainline serve` doesn't set one up yet, so Summarize reports that no reviewer is configured.
- Review items are the server's own `agent/*` branches, not GitHub pull requests.
- The mount is read-only. Writing through it, and `git status` inside it, aren't built.
- Without `--push-main`, the merge queue only updates the server's copy of `main`. If the server also mirrors GitHub, the next fetch replaces that copy with GitHub's `main`.
- AST-aware ("semantic") merging isn't built.

## Security notes

- Transcripts can contain secrets. They stay in `.mainline/`, which `mainline install` adds to `.gitignore`; never commit that folder or any database file.
- Claude summaries send the commit messages and the diff to the Anthropic API. Transcripts are never sent.
- The server never force-pushes, and only pushes `main` when you pass `--push-main`.

## Development

Run the full test suite from the repository root:

```bash
uv run pytest
```

The tests use local bare repositories as stand-ins for GitHub, plus a fake CI runner and LLM reviewer, so they never touch the network. The real FUSE mount test only runs with `MAINLINE_TEST_FUSE=1` on a machine with FUSE.

## License

MIT
