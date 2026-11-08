"""FastAPI service for landing agent commits."""

from __future__ import annotations

import re
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from . import gitwrite, provenance
from .gitwrite import OpError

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


def create_app(
    repos_root: str | Path,
    db_path: str | Path,
    *,
    author_name: str = "agentcommit",
    author_email: str = "agentcommit@localhost",
) -> FastAPI:
    """Create the commit API app rooted at ``repos_root``."""
    repos_root = Path(repos_root)
    db_path = Path(db_path)

    app = FastAPI()

    @app.post("/repos/{repo}/changes", response_model=ChangeResponse)
    def create_change(repo: str, request: ChangeRequest) -> JSONResponse:
        if _REPO_NAME.fullmatch(repo) is None:
            raise HTTPException(status_code=404, detail=f"unknown repository: {repo}")
        repo_path = repos_root / f"{repo}.git"
        if not repo_path.is_dir():
            raise HTTPException(status_code=404, detail=f"unknown repository: {repo}")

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
            raise HTTPException(status_code=400, detail="commit message must not be empty")

        try:
            message = provenance.with_trailers(request.message, prov)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        if request.author is not None:
            name, email = _validate_author(request.author)
        else:
            name, email = author_name, author_email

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
            return JSONResponse(
                content=body.model_dump(exclude_none=True), status_code=201
            )

        if result.status == "conflict":
            body = ChangeResponse(status="conflict", conflicts=result.conflicts)
            return JSONResponse(
                content=body.model_dump(exclude_none=True), status_code=409
            )

        body = ChangeResponse(status="retry_exhausted", conflicts=[])
        return JSONResponse(content=body.model_dump(exclude_none=True), status_code=409)

    return app
