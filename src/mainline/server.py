"""FastAPI service for landing agent commits."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from urllib.parse import parse_qs, quote

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from . import gitread, gitwrite, idempotency, leases, llmreview, mergequeue, predict, provenance, pushretry, review, risk, scopes, store, tokens
from . import audit as audit_log
from . import policy as policy_mod
from . import upstream as upstream_sync
from .gitwrite import OpError
from .leases import LeaseConflict, LeaseError
from .upstream import UpstreamError

_REPO_NAME = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]*")
_FORBIDDEN_AUTHOR = set("<>\n\r")
_SHA40 = re.compile(r"[0-9a-f]{40}")
_IMMUTABLE = "public, max-age=31536000, immutable"

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


class Author(BaseModel):
    name: str
    email: str


class ProvenanceInput(BaseModel):
    model: str
    session_id: str
    prompt: str | None = None
    tests: str | None = None
    transcript: str | None = None


class ChangeRequest(BaseModel):
    branch: str
    base: str
    ops: list[dict]
    message: str
    author: Author | None = None
    provenance: ProvenanceInput


class ChangeResponse(BaseModel):
    status: str
    sha: str | None = None
    branch: str | None = None
    conflicts: list[str] | None = None


class LeaseCreate(BaseModel):
    path: str
    mode: str
    holder: str | None = None
    ttl_seconds: int | None = None


class LeaseRenew(BaseModel):
    holder: str | None = None
    ttl_seconds: int | None = None


class CheckRequest(BaseModel):
    paths: list[str]
    holder: str | None = None
    branch: str | None = None


class QueueEnqueue(BaseModel):
    branch: str
    session_id: str | None = None


class ApproveRequest(BaseModel):
    reviewer: str | None = None


class SummarizeRequest(BaseModel):
    refresh: bool = False


def _queue_json(entry) -> dict:
    return {
        "id": entry.id,
        "repo": entry.repo,
        "branch": entry.branch,
        "sha": entry.sha,
        "session_id": entry.session_id,
        "status": entry.status,
        "flaky": entry.flaky,
        "log": entry.log,
        "merged_sha": entry.merged_sha,
        "created_at": entry.created_at.isoformat(),
        "updated_at": entry.updated_at.isoformat(),
    }


def _op_paths(ops) -> list[str]:
    paths: list[str] = []
    for op in ops:
        if not isinstance(op, dict):
            continue
        for field in ("write", "delete"):
            value = op.get(field)
            if isinstance(value, str):
                paths.append(value)
    return paths


def _lease_json(lease) -> dict:
    """Serialize a lease for API responses."""
    return {
        "id": lease.id,
        "repo": lease.repo,
        "path": lease.path,
        "mode": lease.mode,
        "holder": lease.holder,
        "created_at": lease.created_at.isoformat(),
        "expires_at": lease.expires_at.isoformat(),
        "released_at": (
            lease.released_at.isoformat() if lease.released_at is not None else None
        ),
    }


def _validate_author(author: Author) -> tuple[str, str]:
    for value in (author.name, author.email):
        if not value or any(ch in _FORBIDDEN_AUTHOR for ch in value):
            raise HTTPException(status_code=400, detail="invalid author name or email")
    return author.name, author.email


def _handle_read_error(exc: gitread.GitReadError) -> None:
    if isinstance(exc, gitread.NotFound):
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if isinstance(exc, gitread.BadRequest):
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    raise HTTPException(status_code=500, detail=str(exc)) from exc


def create_app(
    repos_root: str | Path,
    db_path: str | Path,
    *,
    author_name: str = "mainline",
    author_email: str = "mainline@localhost",
    upstream: bool = False,
    require_auth: bool = False,
    audit: bool = False,
    enforce_leases: bool = False,
    reviewer=None,
    policy=None,
    risk_config=None,
) -> FastAPI:
    """Create the commit API app rooted at ``repos_root``."""
    repos_root = Path(repos_root)
    db_path = Path(db_path)

    def authenticate(http_request: Request) -> None:
        if http_request.url.path.startswith("/review"):
            token = None
            cookie = http_request.cookies.get("mainline_token")
            if cookie:
                try:
                    token = tokens.verify_token(db_path, cookie)
                except tokens.TokenError:
                    token = None
            http_request.state.token = token
            return
        if not require_auth:
            http_request.state.token = None
            return
        header = http_request.headers.get("authorization")
        token = None
        if header:
            scheme, _, value = header.partition(" ")
            if scheme.lower() == "bearer" and value:
                try:
                    token = tokens.verify_token(db_path, value)
                except tokens.TokenError:
                    token = None
        if token is None:
            raise HTTPException(
                status_code=401,
                detail="invalid or expired token",
                headers={"WWW-Authenticate": "Bearer"},
            )
        http_request.state.token = token

    def require_repo_scope(token, repo: str) -> None:
        if token is not None and not scopes.repo_allowed(token, repo):
            raise HTTPException(
                status_code=403, detail=f"token does not allow repo {repo}"
            )

    def require_action(token, action: str) -> None:
        if token is not None and not scopes.action_allowed(token, action):
            raise HTTPException(
                status_code=403, detail=f"token does not allow action {action}"
            )

    def require_path(token, path: str) -> None:
        if token is not None and not scopes.path_allowed(token, path):
            raise HTTPException(
                status_code=403, detail=f"token does not allow path {path}"
            )

    def resolve_holder(token, requested: str | None) -> str:
        if token is not None and token.session_id:
            if requested is not None and requested != token.session_id:
                raise HTTPException(
                    status_code=403,
                    detail="token is bound to a different session",
                )
            return token.session_id
        if not requested:
            raise HTTPException(status_code=400, detail="holder is required")
        return requested

    def valid_lease_path(path: str) -> str:
        try:
            return leases._validate_path(path)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    def repo_from_path(path: str) -> str | None:
        prefix = "/repos/"
        if path.startswith(prefix):
            name = path[len(prefix):].split("/", 1)[0]
            return name or None
        return None

    app = FastAPI(dependencies=[Depends(authenticate)])

    if audit:

        @app.middleware("http")
        async def audit_middleware(http_request: Request, call_next):
            try:
                response = await call_next(http_request)
            except Exception as exc:
                try:
                    await run_in_threadpool(
                        audit_log.record,
                        db_path,
                        method=http_request.method,
                        path=http_request.url.path,
                        status=500,
                        repo=repo_from_path(http_request.url.path),
                        token_id=getattr(
                            getattr(http_request.state, "token", None), "id", None
                        ),
                        session_id=getattr(
                            getattr(http_request.state, "token", None),
                            "session_id",
                            None,
                        )
                        or getattr(http_request.state, "audit_session_id", None),
                        detail=exc.__class__.__name__,
                    )
                except Exception:
                    pass
                raise

            token = getattr(http_request.state, "token", None)
            token_id = token.id if token is not None else None
            session_id = token.session_id if token is not None else None
            if session_id is None:
                session_id = getattr(http_request.state, "audit_session_id", None)
            try:
                await run_in_threadpool(
                    audit_log.record,
                    db_path,
                    method=http_request.method,
                    path=http_request.url.path,
                    status=response.status_code,
                    repo=repo_from_path(http_request.url.path),
                    token_id=token_id,
                    session_id=session_id,
                )
            except Exception:
                pass
            return response

    def repo_path_for(repo: str) -> Path:
        if _REPO_NAME.fullmatch(repo) is None:
            raise HTTPException(status_code=404, detail=f"unknown repository: {repo}")
        repo_path = repos_root / f"{repo}.git"
        if not repo_path.is_dir():
            raise HTTPException(status_code=404, detail=f"unknown repository: {repo}")
        return repo_path

    effective_policy = policy if policy is not None else policy_mod.Policy()
    effective_risk = risk_config if risk_config is not None else risk.RiskConfig()

    def review_summary(repo_path: Path, repo: str, item) -> tuple[dict, object]:
        paths = [review_file.path for review_file in item.files]
        tests = [value for commit in item.commits for value in commit.tests]
        overlapping: list[str] = []
        if paths:
            try:
                overlapping = [
                    entry["branch"]
                    for entry in predict.overlapping_branches(
                        repo_path, paths, exclude_branch=item.branch
                    )
                ]
            except ValueError:
                overlapping = []
        result = risk.score(
            [(f.path, f.added, f.removed) for f in item.files],
            tests_trailers=tests,
            queue_status=item.queue_status,
            overlapping_branches=overlapping,
            config=effective_risk,
        )
        required = policy_mod.required_approvals(paths, effective_policy)
        approved = policy_mod.approvals(db_path, repo, item.branch, item.sha)
        auto = policy_mod.auto_approvable(paths, tests, effective_policy)
        llm = llmreview.cached(db_path, repo=repo, branch=item.branch, sha=item.sha)
        summary = {
            "branch": item.branch,
            "sha": item.sha,
            "score": result.score,
            "reasons": result.reasons,
            "file_count": len(item.files),
            "lines_added": item.lines_added,
            "lines_removed": item.lines_removed,
            "required_approvals": required,
            "approvals": approved,
            "auto_approvable": auto,
            "queue_status": item.queue_status,
            "summary": llm.summary if llm is not None else None,
        }
        return summary, llm

    def page_redirect_if_needed(http_request: Request):
        if require_auth and getattr(http_request.state, "token", None) is None:
            return RedirectResponse(
                f"/review/login?next={quote(http_request.url.path)}",
                status_code=303,
            )
        return None

    def page_error(http_request: Request, status: int, message: str) -> HTMLResponse:
        return templates.TemplateResponse(
            http_request,
            "error.html",
            {"status": status, "message": message},
            status_code=status,
        )

    def origin_ok(http_request: Request) -> bool:
        expected = f"{http_request.url.scheme}://{http_request.url.netloc}"
        return http_request.headers.get("origin") == expected

    async def form_values(http_request: Request) -> dict[str, str]:
        raw = await http_request.body()
        try:
            parsed = parse_qs(raw.decode("utf-8"), keep_blank_values=True)
        except UnicodeDecodeError:
            return {}
        return {key: values[0] for key, values in parsed.items() if values}

    def approve_item(repo_path: Path, repo: str, item, reviewer_name: str) -> dict:
        try:
            policy_mod.approve(
                db_path,
                repo=repo,
                branch=item.branch,
                sha=item.sha,
                reviewer=reviewer_name,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        approved = policy_mod.approvals(db_path, repo, item.branch, item.sha)
        required = policy_mod.required_approvals(
            [f.path for f in item.files], effective_policy
        )

        queued_entry = None
        for entry in mergequeue.list_entries(db_path, repo):
            if entry.branch == item.branch and entry.status in ("queued", "testing"):
                queued_entry = entry
                break

        if len(approved) >= required and queued_entry is None:
            session_id = None
            for commit in item.commits:
                if commit.session_ids:
                    session_id = commit.session_ids[0]
                    break
            try:
                queued_entry = mergequeue.enqueue(
                    db_path,
                    repo=repo,
                    branch=item.branch,
                    sha=item.sha,
                    session_id=session_id,
                )
            except ValueError:
                for entry in mergequeue.list_entries(db_path, repo):
                    if (
                        entry.branch == item.branch
                        and entry.status in ("queued", "testing")
                    ):
                        queued_entry = entry
                        break

        return {
            "branch": item.branch,
            "sha": item.sha,
            "approvals": approved,
            "required_approvals": required,
            "queued": queued_entry is not None,
            "queue_entry_id": queued_entry.id if queued_entry is not None else None,
        }

    def summarize_item(repo_path: Path, repo: str, item, refresh: bool) -> dict:
        if reviewer is None:
            raise HTTPException(status_code=503, detail="no reviewer configured")
        description = "\n\n".join(
            f"{commit.subject}\n\n{commit.body}" for commit in item.commits
        )
        try:
            result = llmreview.review_and_cache(
                db_path,
                reviewer,
                repo=repo,
                branch=item.branch,
                sha=item.sha,
                description=description,
                diff=review.diff(repo_path, item),
                refresh=refresh,
            )
        except llmreview.LLMReviewError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return {
            "summary": result.summary,
            "mismatches": result.mismatches,
            "model": result.model,
        }

    def collect_transcripts(item) -> dict[str, str]:
        transcripts: dict[str, str] = {}
        if not Path(db_path).exists():
            return transcripts
        conn = store.open_store(db_path)
        try:
            seen: set[str] = set()
            for commit in item.commits:
                for session_id in commit.session_ids:
                    if session_id in seen:
                        continue
                    seen.add(session_id)
                    text = store.get_session(conn, session_id)
                    if text is not None:
                        transcripts[session_id] = "\n".join(
                            text.splitlines()[-200:]
                        )
        finally:
            conn.close()
        return transcripts

    def _run_change(
        repo_path: Path, repo: str, request: ChangeRequest
    ) -> tuple[int, dict]:
        branch = request.branch
        if not branch.startswith("agent/") or len(branch) <= len("agent/"):
            raise HTTPException(
                status_code=403, detail="only branches under agent/ are allowed"
            )
        try:
            gitwrite.validate_branch(repo_path, branch)
        except OpError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        try:
            prov = provenance.Provenance(
                model=request.provenance.model,
                session_id=request.provenance.session_id,
                prompt=request.provenance.prompt,
                tests=request.provenance.tests,
                transcript=request.provenance.transcript,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        if not request.message.strip():
            raise HTTPException(
                status_code=400, detail="commit message must not be empty"
            )

        try:
            message = provenance.with_trailers(request.message, prov)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        if request.author is not None:
            name, email = _validate_author(request.author)
        else:
            name, email = author_name, author_email

        if upstream:
            try:
                upstream_sync.fetch(repo_path)
            except UpstreamError:
                pass

        try:
            result = gitwrite.apply_change(
                repo_path, branch, request.base, request.ops, message, name, email
            )
        except (OpError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        if result.status in ("committed", "merged"):
            provenance.save_provenance(db_path, prov)
            body = ChangeResponse(
                status=result.status, sha=result.sha, branch=branch
            )
            content = body.model_dump(exclude_none=True)
            if upstream:
                try:
                    upstream_sync.push_branch(repo_path, branch)
                    pushretry.clear(db_path, repo, branch)
                    content["pushed"] = True
                except UpstreamError as exc:
                    pushretry.record_failure(db_path, repo, branch, str(exc))
                    content["pushed"] = False
                    content["push_error"] = str(exc)

            op_paths = _op_paths(request.ops)
            warnings: list[dict] = []
            for item in leases.conflicts(
                db_path, repo, op_paths, request.provenance.session_id
            ):
                warnings.append(
                    {
                        "kind": "lease",
                        "path": item.path,
                        "holder": item.holder,
                        "lease_id": item.id,
                    }
                )
            try:
                branch_overlaps = predict.overlapping_branches(
                    repo_path, op_paths, exclude_branch=branch
                )
            except ValueError:
                branch_overlaps = []
            for item in branch_overlaps:
                warnings.append(
                    {
                        "kind": "branch",
                        "branch": item["branch"],
                        "paths": item["paths"],
                    }
                )
            if warnings:
                content["warnings"] = warnings
            return 201, content

        if result.status == "conflict":
            body = ChangeResponse(status="conflict", conflicts=result.conflicts)
            return 409, body.model_dump(exclude_none=True)

        body = ChangeResponse(status="retry_exhausted", conflicts=[])
        return 409, body.model_dump(exclude_none=True)

    @app.post("/repos/{repo}/changes", response_model=ChangeResponse)
    def create_change(
        repo: str, request: ChangeRequest, http_request: Request
    ) -> JSONResponse:
        token = http_request.state.token
        http_request.state.audit_session_id = request.provenance.session_id
        require_repo_scope(token, repo)
        repo_path = repo_path_for(repo)

        if token is not None:
            require_action(token, "commit")
            branch = request.branch
            if not branch.startswith("agent/") or len(branch) <= len("agent/"):
                raise HTTPException(
                    status_code=403, detail="only branches under agent/ are allowed"
                )
            if not scopes.branch_allowed(token, branch):
                raise HTTPException(
                    status_code=403, detail=f"token does not allow branch {branch}"
                )
            for op in request.ops:
                if not isinstance(op, dict):
                    continue
                for field in ("write", "delete"):
                    value = op.get(field)
                    if isinstance(value, str) and not scopes.path_allowed(token, value):
                        raise HTTPException(
                            status_code=403,
                            detail=f"token does not allow path {value}",
                        )
            if (
                token.session_id is not None
                and token.session_id != request.provenance.session_id
            ):
                raise HTTPException(
                    status_code=403,
                    detail="token is bound to a different session",
                )

        if enforce_leases:
            locked = leases.conflicts(
                db_path, repo, _op_paths(request.ops), request.provenance.session_id
            )
            if locked:
                return JSONResponse(
                    content={
                        "status": "locked",
                        "leases": [_lease_json(item) for item in locked],
                    },
                    status_code=423,
                )

        key = http_request.headers.get("idempotency-key")
        if key is not None and (key == "" or len(key) > 200):
            raise HTTPException(
                status_code=400,
                detail="Idempotency-Key must be between 1 and 200 characters",
            )

        if key is not None:
            req_hash = idempotency.request_hash(request.model_dump())
            outcome, stored_status, stored_body = idempotency.begin(
                db_path, repo, key, req_hash
            )
            if outcome == "replay":
                return JSONResponse(content=stored_body, status_code=stored_status)
            if outcome == "mismatch":
                raise HTTPException(
                    status_code=422,
                    detail="Idempotency-Key was already used with a different request",
                )
            if outcome == "in_progress":
                raise HTTPException(
                    status_code=409,
                    detail="a request with this Idempotency-Key is still running",
                )

        try:
            status_code, content = _run_change(repo_path, repo, request)
        except Exception:
            if key is not None:
                idempotency.abandon(db_path, repo, key)
            raise

        if key is not None:
            idempotency.finish(db_path, repo, key, status_code, content)
        return JSONResponse(content=content, status_code=status_code)

    @app.get("/repos/{repo}/tree")
    def read_tree(
        repo: str,
        http_request: Request,
        rev: str = Query("main"),
        path: str = Query(""),
    ) -> dict:
        token = http_request.state.token
        require_repo_scope(token, repo)
        repo_path = repo_path_for(repo)
        require_action(token, "read")
        require_path(token, path)
        try:
            sha = gitread.resolve(repo_path, rev)
            entries = gitread.list_tree(repo_path, sha, path)
        except gitread.GitReadError as exc:
            _handle_read_error(exc)
        return {"rev": sha, "path": path, "entries": entries}

    @app.get("/repos/{repo}/file")
    def read_file_endpoint(
        repo: str,
        http_request: Request,
        path: str = Query(...),
        rev: str = Query("main"),
    ) -> Response:
        token = http_request.state.token
        require_repo_scope(token, repo)
        repo_path = repo_path_for(repo)
        require_action(token, "read")
        require_path(token, path)
        try:
            sha = gitread.resolve(repo_path, rev)
            data = gitread.read_file(repo_path, sha, path)
        except gitread.GitReadError as exc:
            _handle_read_error(exc)
        return Response(
            content=data,
            media_type="application/octet-stream",
            headers={"X-Commit-Sha": sha},
        )

    @app.get("/repos/{repo}/diff")
    def diff_endpoint(
        repo: str,
        http_request: Request,
        a: str = Query(...),
        b: str = Query(...),
    ) -> PlainTextResponse:
        token = http_request.state.token
        require_repo_scope(token, repo)
        repo_path = repo_path_for(repo)
        require_action(token, "read")
        if token is not None and not scopes.has_full_path_access(token):
            raise HTTPException(
                status_code=403, detail="token does not allow full diff access"
            )
        try:
            text = gitread.diff(repo_path, a, b)
        except gitread.GitReadError as exc:
            _handle_read_error(exc)
        return PlainTextResponse(text)

    @app.get("/repos/{repo}/refs/{branch:path}")
    def read_ref(repo: str, branch: str, http_request: Request) -> dict:
        token = http_request.state.token
        require_repo_scope(token, repo)
        repo_path = repo_path_for(repo)
        require_action(token, "read")
        try:
            gitwrite.validate_branch(repo_path, branch)
        except OpError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        try:
            sha = gitread.resolve(repo_path, f"refs/heads/{branch}")
        except gitread.GitReadError as exc:
            _handle_read_error(exc)
        return {"branch": branch, "sha": sha}

    @app.post("/repos/{repo}/leases")
    def create_lease(repo: str, body: LeaseCreate, http_request: Request):
        token = http_request.state.token
        require_repo_scope(token, repo)
        repo_path_for(repo)

        if body.mode not in ("read", "write"):
            raise HTTPException(status_code=400, detail=f"invalid mode: {body.mode}")
        require_action(token, "read" if body.mode == "read" else "commit")
        require_path(token, body.path)
        holder = resolve_holder(token, body.holder)
        ttl = 600 if body.ttl_seconds is None else body.ttl_seconds
        try:
            lease = leases.acquire(
                db_path,
                repo=repo,
                path=body.path,
                mode=body.mode,
                holder=holder,
                ttl_seconds=ttl,
            )
        except LeaseConflict as exc:
            return JSONResponse(
                content={
                    "status": "conflict",
                    "conflicts": [_lease_json(item) for item in exc.conflicts],
                },
                status_code=409,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JSONResponse(content=_lease_json(lease), status_code=201)

    @app.get("/repos/{repo}/leases")
    def list_leases(
        repo: str, http_request: Request, path: str | None = Query(None)
    ) -> dict:
        token = http_request.state.token
        require_repo_scope(token, repo)
        repo_path_for(repo)
        require_action(token, "read")

        if path is None:
            if token is not None and not scopes.has_full_path_access(token):
                raise HTTPException(
                    status_code=403,
                    detail="token does not allow listing every path",
                )
            active_path = None
        else:
            require_path(token, path)
            active_path = valid_lease_path(path)

        return {"leases": [_lease_json(item) for item in leases.active(db_path, repo, active_path)]}

    @app.post("/repos/{repo}/leases/{lease_id}/renew")
    def renew_lease(
        repo: str, lease_id: str, body: LeaseRenew, http_request: Request
    ):
        token = http_request.state.token
        require_repo_scope(token, repo)
        repo_path_for(repo)
        holder = resolve_holder(token, body.holder)

        lease = leases.get(db_path, lease_id)
        if lease is None or lease.repo != repo:
            raise HTTPException(status_code=404, detail="unknown lease")
        ttl = 600 if body.ttl_seconds is None else body.ttl_seconds
        try:
            renewed = leases.renew(db_path, lease_id, holder, ttl_seconds=ttl)
        except LeaseError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return _lease_json(renewed)

    @app.delete("/repos/{repo}/leases/{lease_id}")
    def release_lease(
        repo: str,
        lease_id: str,
        http_request: Request,
        holder: str | None = Query(None),
    ) -> Response:
        token = http_request.state.token
        require_repo_scope(token, repo)
        repo_path_for(repo)
        resolved = resolve_holder(token, holder)

        lease = leases.get(db_path, lease_id)
        if lease is None or lease.repo != repo:
            raise HTTPException(status_code=404, detail="unknown lease")
        if not leases.release(db_path, lease_id, resolved):
            raise HTTPException(status_code=404, detail="unknown lease")
        return Response(status_code=204)

    @app.post("/repos/{repo}/check")
    def check_paths(repo: str, body: CheckRequest, http_request: Request) -> dict:
        token = http_request.state.token
        require_repo_scope(token, repo)
        repo_path = repo_path_for(repo)
        require_action(token, "read")

        if not body.paths:
            raise HTTPException(status_code=400, detail="paths must not be empty")
        paths = [valid_lease_path(path) for path in body.paths]
        for path in paths:
            require_path(token, path)

        holder = body.holder
        if token is not None and token.session_id:
            if holder is not None and holder != token.session_id:
                raise HTTPException(
                    status_code=403,
                    detail="token is bound to a different session",
                )
            holder = token.session_id

        found = [
            lease
            for lease in leases.active(db_path, repo)
            if lease.holder != holder
            and any(leases.overlaps(lease.path, path) for path in paths)
        ]

        try:
            branches = predict.overlapping_branches(
                repo_path, paths, exclude_branch=body.branch
            )
        except ValueError:
            branches = []

        return {
            "leases": [_lease_json(lease) for lease in found],
            "branches": branches,
        }

    @app.post("/repos/{repo}/queue")
    def enqueue_branch(repo: str, body: QueueEnqueue, http_request: Request):
        token = http_request.state.token
        require_repo_scope(token, repo)
        repo_path = repo_path_for(repo)
        require_action(token, "commit")

        branch = body.branch
        if not branch.startswith("agent/") or len(branch) <= len("agent/"):
            raise HTTPException(
                status_code=403, detail="only branches under agent/ are allowed"
            )
        if token is not None and not scopes.branch_allowed(token, branch):
            raise HTTPException(
                status_code=403, detail=f"token does not allow branch {branch}"
            )
        try:
            gitwrite.validate_branch(repo_path, branch)
        except OpError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        try:
            sha = gitread.resolve(repo_path, f"refs/heads/{branch}")
        except gitread.GitReadError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        session_id = body.session_id
        if token is not None and token.session_id:
            if session_id is not None and session_id != token.session_id:
                raise HTTPException(
                    status_code=403,
                    detail="token is bound to a different session",
                )
            session_id = token.session_id

        for existing in mergequeue.list_entries(db_path, repo):
            if existing.branch == branch and existing.status in ("queued", "testing"):
                raise HTTPException(
                    status_code=409, detail="branch is already queued"
                )

        try:
            entry = mergequeue.enqueue(
                db_path,
                repo=repo,
                branch=branch,
                sha=sha,
                session_id=session_id,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JSONResponse(content=_queue_json(entry), status_code=201)

    @app.get("/repos/{repo}/queue")
    def list_queue(
        repo: str,
        http_request: Request,
        status: str | None = Query(None),
    ) -> dict:
        token = http_request.state.token
        require_repo_scope(token, repo)
        repo_path_for(repo)
        require_action(token, "read")

        try:
            entries = mergequeue.list_entries(db_path, repo, status)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"entries": [_queue_json(entry) for entry in entries]}

    @app.get("/repos/{repo}/queue/{entry_id}")
    def get_queue_entry(repo: str, entry_id: str, http_request: Request) -> dict:
        token = http_request.state.token
        require_repo_scope(token, repo)
        repo_path_for(repo)
        require_action(token, "read")

        entry = mergequeue.get(db_path, entry_id)
        if entry is None or entry.repo != repo:
            raise HTTPException(status_code=404, detail="unknown queue entry")
        return _queue_json(entry)

    @app.delete("/repos/{repo}/queue/{entry_id}")
    def delete_queue_entry(repo: str, entry_id: str, http_request: Request) -> Response:
        token = http_request.state.token
        require_repo_scope(token, repo)
        repo_path_for(repo)

        entry = mergequeue.get(db_path, entry_id)
        if entry is None or entry.repo != repo:
            raise HTTPException(status_code=404, detail="unknown queue entry")

        require_action(token, "commit")
        if token is not None and not scopes.branch_allowed(token, entry.branch):
            raise HTTPException(
                status_code=403,
                detail=f"token does not allow branch {entry.branch}",
            )
        if not mergequeue.remove(db_path, entry_id):
            raise HTTPException(
                status_code=409, detail="entry is not queued"
            )
        return Response(status_code=204)

    @app.get("/review/login")
    def review_login_page(
        http_request: Request, next: str | None = Query(None)
    ) -> HTMLResponse:
        return templates.TemplateResponse(
            http_request,
            "login.html",
            {"next_url": next or "/review/"},
        )

    @app.post("/review/login")
    async def review_login(http_request: Request) -> Response:
        values = await form_values(http_request)
        token_string = values.get("token", "")
        try:
            tokens.verify_token(db_path, token_string)
        except tokens.TokenError:
            return page_error(http_request, 401, "invalid or expired token")

        target = values.get("next", "")
        if not target.startswith("/review/"):
            target = "/review/"
        response = RedirectResponse(target, status_code=303)
        response.set_cookie(
            "mainline_token",
            token_string,
            path="/review",
            httponly=True,
            samesite="strict",
            secure=http_request.url.scheme == "https",
        )
        return response

    @app.post("/review/logout")
    def review_logout(http_request: Request) -> Response:
        if not origin_ok(http_request):
            return page_error(http_request, 403, "invalid origin")
        response = RedirectResponse("/review/login", status_code=303)
        response.delete_cookie("mainline_token", path="/review")
        return response

    @app.get("/review/{repo}")
    def review_inbox(repo: str, http_request: Request) -> Response:
        redirect = page_redirect_if_needed(http_request)
        if redirect is not None:
            return redirect
        token = http_request.state.token
        try:
            require_repo_scope(token, repo)
            repo_path = repo_path_for(repo)
            require_action(token, "read")

            rows = []
            for item in review.list_items(repo_path, db_path, repo):
                summary, _ = review_summary(repo_path, repo, item)
                rows.append(summary)
            rows.sort(key=lambda row: (-row["score"], row["branch"]))

            recent_entries = mergequeue.recent(db_path, repo)
            recent_rows = []
            for entry in recent_entries:
                log_line = None
                if entry.status in ("rejected", "reverted") and entry.log:
                    log_line = next(
                        (line.strip() for line in entry.log.splitlines() if line.strip()),
                        None,
                    )
                recent_rows.append(
                    {
                        "branch": entry.branch,
                        "status": entry.status,
                        "merged_sha_short": entry.merged_sha[:7] if entry.merged_sha else None,
                        "updated_at": entry.updated_at.isoformat(),
                        "log_line": log_line,
                    }
                )
            merged_recent = sum(1 for entry in recent_entries if entry.status == "merged")
        except HTTPException as exc:
            return page_error(http_request, exc.status_code, str(exc.detail))

        return templates.TemplateResponse(
            http_request,
            "inbox.html",
            {
                "repo": repo,
                "items": rows,
                "recent": recent_rows,
                "merged_recent": merged_recent,
            },
        )

    @app.post("/review/{repo}/{branch:path}/approve")
    async def review_approve_form(
        repo: str, branch: str, http_request: Request
    ) -> Response:
        if not origin_ok(http_request):
            return page_error(http_request, 403, "invalid origin")
        redirect = page_redirect_if_needed(http_request)
        if redirect is not None:
            return redirect
        token = http_request.state.token
        values = await form_values(http_request)

        try:
            require_repo_scope(token, repo)
            repo_path = repo_path_for(repo)
            require_action(token, "review")
            item = review.get_item(repo_path, db_path, repo, branch)
            if item is None:
                raise HTTPException(status_code=404, detail="nothing to review")

            if token is not None:
                reviewer_name = token.label if token.label else token.id
            else:
                reviewer_name = values.get("reviewer", "")
                if not reviewer_name:
                    raise HTTPException(
                        status_code=400, detail="reviewer is required"
                    )
            approve_item(repo_path, repo, item, reviewer_name)
        except HTTPException as exc:
            return page_error(http_request, exc.status_code, str(exc.detail))

        return RedirectResponse(f"/review/{repo}/{branch}", status_code=303)

    @app.post("/review/{repo}/{branch:path}/summarize")
    async def review_summarize_form(
        repo: str, branch: str, http_request: Request
    ) -> Response:
        if not origin_ok(http_request):
            return page_error(http_request, 403, "invalid origin")
        redirect = page_redirect_if_needed(http_request)
        if redirect is not None:
            return redirect
        token = http_request.state.token
        values = await form_values(http_request)

        try:
            require_repo_scope(token, repo)
            repo_path = repo_path_for(repo)
            require_action(token, "review")
            item = review.get_item(repo_path, db_path, repo, branch)
            if item is None:
                raise HTTPException(status_code=404, detail="nothing to review")
            refresh = values.get("refresh") == "1"
            summarize_item(repo_path, repo, item, refresh)
        except HTTPException as exc:
            if exc.status_code in (502, 503):
                message = quote(str(exc.detail))
                return RedirectResponse(
                    f"/review/{repo}/{branch}?error={message}", status_code=303
                )
            return page_error(http_request, exc.status_code, str(exc.detail))

        return RedirectResponse(f"/review/{repo}/{branch}", status_code=303)

    @app.get("/review/{repo}/{branch:path}")
    def review_detail_page(
        repo: str, branch: str, http_request: Request
    ) -> Response:
        redirect = page_redirect_if_needed(http_request)
        if redirect is not None:
            return redirect
        token = http_request.state.token
        error = http_request.query_params.get("error")

        try:
            require_repo_scope(token, repo)
            repo_path = repo_path_for(repo)
            require_action(token, "read")
            item = review.get_item(repo_path, db_path, repo, branch)
            if item is None:
                raise HTTPException(status_code=404, detail="nothing to review")
        except HTTPException as exc:
            return page_error(http_request, exc.status_code, str(exc.detail))

        summary, llm = review_summary(repo_path, repo, item)
        transcripts = None
        if token is None or scopes.action_allowed(token, "review"):
            transcripts = collect_transcripts(item)

        return templates.TemplateResponse(
            http_request,
            "detail.html",
            {
                "repo": repo,
                "item": summary,
                "llm": llm,
                "commits": item.commits,
                "files": item.files,
                "diff": review.diff(repo_path, item),
                "transcripts": transcripts,
                "approvals": summary["approvals"],
                "show_reviewer": token is None,
                "error": error,
            },
        )

    @app.get("/repos/{repo}/reviews")
    def list_reviews(repo: str, http_request: Request) -> dict:
        token = http_request.state.token
        require_repo_scope(token, repo)
        repo_path = repo_path_for(repo)
        require_action(token, "read")

        rows = []
        for item in review.list_items(repo_path, db_path, repo):
            summary, _ = review_summary(repo_path, repo, item)
            rows.append(summary)
        rows.sort(key=lambda row: (-row["score"], row["branch"]))
        recent = [_queue_json(entry) for entry in mergequeue.recent(db_path, repo)]
        return {"items": rows, "recent": recent}

    @app.post("/repos/{repo}/reviews/{branch:path}/approve")
    def approve_review(
        repo: str,
        branch: str,
        http_request: Request,
        body: ApproveRequest | None = None,
    ) -> dict:
        token = http_request.state.token
        require_repo_scope(token, repo)
        repo_path = repo_path_for(repo)
        require_action(token, "review")

        item = review.get_item(repo_path, db_path, repo, branch)
        if item is None:
            raise HTTPException(status_code=404, detail="nothing to review")

        if token is not None:
            reviewer_name = token.label if token.label else token.id
        else:
            reviewer_name = body.reviewer if body is not None else None
            if not reviewer_name:
                raise HTTPException(status_code=400, detail="reviewer is required")

        return approve_item(repo_path, repo, item, reviewer_name)

    @app.post("/repos/{repo}/reviews/{branch:path}/summarize")
    def summarize_review(
        repo: str,
        branch: str,
        http_request: Request,
        body: SummarizeRequest | None = None,
    ) -> dict:
        token = http_request.state.token
        require_repo_scope(token, repo)
        repo_path = repo_path_for(repo)
        require_action(token, "review")

        item = review.get_item(repo_path, db_path, repo, branch)
        if item is None:
            raise HTTPException(status_code=404, detail="nothing to review")

        refresh = body.refresh if body is not None else False
        return summarize_item(repo_path, repo, item, refresh)

    @app.get("/repos/{repo}/reviews/{branch:path}")
    def review_detail(repo: str, branch: str, http_request: Request) -> dict:
        token = http_request.state.token
        require_repo_scope(token, repo)
        repo_path = repo_path_for(repo)
        require_action(token, "read")

        item = review.get_item(repo_path, db_path, repo, branch)
        if item is None:
            raise HTTPException(status_code=404, detail="nothing to review")

        summary, llm = review_summary(repo_path, repo, item)
        detail = dict(summary)
        detail["commits"] = [
            {
                "sha": commit.sha,
                "subject": commit.subject,
                "body": commit.body,
                "session_ids": commit.session_ids,
                "models": commit.models,
                "tests": commit.tests,
            }
            for commit in item.commits
        ]
        detail["files"] = [
            {
                "path": review_file.path,
                "added": review_file.added,
                "removed": review_file.removed,
                "binary": review_file.binary,
            }
            for review_file in item.files
        ]
        detail["diff"] = review.diff(repo_path, item)
        detail["llm"] = (
            {
                "summary": llm.summary,
                "mismatches": llm.mismatches,
                "model": llm.model,
            }
            if llm is not None
            else None
        )

        if token is None or scopes.action_allowed(token, "review"):
            detail["transcripts"] = collect_transcripts(item)

        return detail

    def require_object_access(token, repo: str) -> Path:
        require_repo_scope(token, repo)
        repo_path = repo_path_for(repo)
        require_action(token, "read")
        if token is not None and not scopes.has_full_path_access(token):
            raise HTTPException(
                status_code=403,
                detail="token does not allow full path access",
            )
        return repo_path

    def classify_object(repo_path: Path, sha: str) -> str:
        proc = subprocess.run(
            ["git", "-C", str(repo_path), "cat-file", "-t", sha],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        if proc.returncode != 0:
            raise HTTPException(status_code=404, detail="object not found")
        return proc.stdout.strip()

    @app.get("/repos/{repo}/commits/{rev:path}")
    def get_commit_object(repo: str, rev: str, http_request: Request) -> dict:
        token = http_request.state.token
        repo_path = require_object_access(token, repo)
        try:
            sha = gitread.resolve(repo_path, rev)
        except gitread.BadRequest as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except gitread.NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        proc = subprocess.run(
            ["git", "-C", str(repo_path), "rev-parse", f"{sha}^{{tree}}"],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        tree = proc.stdout.strip()
        if proc.returncode != 0 or not tree:
            raise HTTPException(status_code=404, detail="tree not found")
        return {"sha": sha, "tree": tree}

    @app.get("/repos/{repo}/trees/{sha}")
    def get_tree_object(repo: str, sha: str, http_request: Request) -> Response:
        token = http_request.state.token
        repo_path = require_object_access(token, repo)
        if _SHA40.fullmatch(sha) is None:
            raise HTTPException(status_code=400, detail="invalid object sha")
        if classify_object(repo_path, sha) != "tree":
            raise HTTPException(status_code=404, detail="object is not a tree")

        listing = subprocess.run(
            ["git", "-C", str(repo_path), "ls-tree", "-l", "-z", sha],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        if listing.returncode != 0:
            raise HTTPException(status_code=404, detail="tree not found")

        entries = []
        for record in listing.stdout.split("\0"):
            if not record:
                continue
            meta, _, name = record.partition("\t")
            fields = meta.split()
            if len(fields) < 4:
                continue
            mode, kind, object_sha, size = fields[:4]
            if kind not in ("blob", "tree", "commit"):
                continue
            entries.append(
                {
                    "name": name,
                    "mode": mode,
                    "type": kind,
                    "sha": object_sha,
                    "size": int(size) if kind == "blob" else None,
                }
            )
        return JSONResponse(
            content={"sha": sha, "entries": entries},
            headers={"Cache-Control": _IMMUTABLE},
        )

    @app.get("/repos/{repo}/blobs/{sha}")
    def get_blob_object(repo: str, sha: str, http_request: Request) -> Response:
        token = http_request.state.token
        repo_path = require_object_access(token, repo)
        if _SHA40.fullmatch(sha) is None:
            raise HTTPException(status_code=400, detail="invalid object sha")
        if classify_object(repo_path, sha) != "blob":
            raise HTTPException(status_code=404, detail="object is not a blob")

        proc = subprocess.run(
            ["git", "-C", str(repo_path), "cat-file", "blob", sha],
            capture_output=True,
        )
        if proc.returncode != 0:
            raise HTTPException(status_code=404, detail="object not found")
        return Response(
            content=proc.stdout,
            media_type="application/octet-stream",
            headers={"Cache-Control": _IMMUTABLE},
        )

    return app
