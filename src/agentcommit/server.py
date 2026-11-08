"""FastAPI service for landing agent commits."""

from __future__ import annotations

import re
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from pydantic import BaseModel

from . import gitread, gitwrite, idempotency, leases, mergequeue, predict, provenance, scopes, tokens
from . import audit as audit_log
from . import upstream as upstream_sync
from .gitwrite import OpError
from .leases import LeaseConflict, LeaseError
from .upstream import UpstreamError

_REPO_NAME = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]*")
_FORBIDDEN_AUTHOR = set("<>\n\r")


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
    author_name: str = "agentcommit",
    author_email: str = "agentcommit@localhost",
    upstream: bool = False,
    require_auth: bool = False,
    audit: bool = False,
    enforce_leases: bool = False,
) -> FastAPI:
    """Create the commit API app rooted at ``repos_root``."""
    repos_root = Path(repos_root)
    db_path = Path(db_path)

    def authenticate(http_request: Request) -> None:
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
                    audit_log.record(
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
                audit_log.record(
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
                    content["pushed"] = True
                except UpstreamError as exc:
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

    return app
