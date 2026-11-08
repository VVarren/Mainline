"""FastAPI service for landing agent commits."""

from __future__ import annotations

import re
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from pydantic import BaseModel

from . import gitread, gitwrite, idempotency, provenance, scopes, tokens
from . import audit as audit_log
from . import upstream as upstream_sync
from .gitwrite import OpError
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

    return app
