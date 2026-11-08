"""FastAPI service for landing agent commits."""

from __future__ import annotations

import re
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from pydantic import BaseModel

from . import gitread, gitwrite, idempotency, provenance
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
) -> FastAPI:
    """Create the commit API app rooted at ``repos_root``."""
    repos_root = Path(repos_root)
    db_path = Path(db_path)

    app = FastAPI()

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
        repo_path = repo_path_for(repo)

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
        rev: str = Query("main"),
        path: str = Query(""),
    ) -> dict:
        repo_path = repo_path_for(repo)
        try:
            sha = gitread.resolve(repo_path, rev)
            entries = gitread.list_tree(repo_path, sha, path)
        except gitread.GitReadError as exc:
            _handle_read_error(exc)
        return {"rev": sha, "path": path, "entries": entries}

    @app.get("/repos/{repo}/file")
    def read_file_endpoint(
        repo: str,
        path: str = Query(...),
        rev: str = Query("main"),
    ) -> Response:
        repo_path = repo_path_for(repo)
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
        a: str = Query(...),
        b: str = Query(...),
    ) -> PlainTextResponse:
        repo_path = repo_path_for(repo)
        try:
            text = gitread.diff(repo_path, a, b)
        except gitread.GitReadError as exc:
            _handle_read_error(exc)
        return PlainTextResponse(text)

    @app.get("/repos/{repo}/refs/{branch:path}")
    def read_ref(repo: str, branch: str) -> dict:
        repo_path = repo_path_for(repo)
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
