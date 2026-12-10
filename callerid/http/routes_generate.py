"""``/generate`` and ``/health``: the caller-facing endpoints."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import PlainTextResponse

from callerid.db.registry import Registry
from callerid.generation.service import NoUsableNumber
from callerid.http.deps import (
    AuthRequired,
    BlockIndexDep,
    BufferDep,
    GeneratorDep,
    MaxAttemptsDep,
    RegistryDep,
)
from callerid.phone import InvalidCid, normalize_cid

router = APIRouter()


@router.get("/generate", response_class=PlainTextResponse)
async def generate(
    request: Request,
    response: Response,
    cid: str,
    generator: GeneratorDep,
    block_index: BlockIndexDep,
    buffer: BufferDep,
    max_attempts: MaxAttemptsDep,
    _auth: AuthRequired,
) -> str:
    if request.method == "HEAD":
        # Starlette registers HEAD on GET routes; HEAD must not consume a candidate.
        raise HTTPException(status_code=405, detail="HEAD not supported")
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Vary"] = "X-API-Key"
    try:
        national = normalize_cid(cid)
    except InvalidCid:
        raise HTTPException(status_code=400, detail="Invalid CID") from None

    # No database access on this path: the in-memory index filters candidates and the
    # buffer accepts the accepted number without blocking.
    try:
        return generator.resolve(national, block_index, buffer, max_attempts)
    except NoUsableNumber:
        raise HTTPException(status_code=503, detail="No usable number available") from None


async def _health(registry: Registry) -> PlainTextResponse:
    if not await registry.reports.ping():
        return PlainTextResponse("UNHEALTHY", status_code=503)
    return PlainTextResponse("OK")


@router.api_route("/health", methods=["GET", "HEAD"], response_class=PlainTextResponse)
async def health(registry: RegistryDep) -> PlainTextResponse:
    """Liveness plus readiness: fails when the database is unreachable."""
    return await _health(registry)


@router.api_route("/", methods=["GET", "HEAD"], response_class=PlainTextResponse)
async def root(registry: RegistryDep) -> PlainTextResponse:
    """Home page: same health check as /health."""
    return await _health(registry)
