"""``/generate`` and ``/health``: the caller-facing endpoints."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException
from fastapi.responses import PlainTextResponse

from callerid.db.registry import Registry
from callerid.generation.service import NoUsableNumber
from callerid.http.deps import (
    AuthRequired,
    GeneratorDep,
    LoadDep,
    MaxAttemptsDep,
    RegistryDep,
)
from callerid.phone import InvalidCid, normalize_cid

router = APIRouter()


@router.get("/generate", response_class=PlainTextResponse)
async def generate(
    cid: str,
    registry: RegistryDep,
    generator: GeneratorDep,
    load: LoadDep,
    max_attempts: MaxAttemptsDep,
    _auth: AuthRequired,
) -> str:
    try:
        national = normalize_cid(cid)
    except InvalidCid:
        raise HTTPException(status_code=400, detail="Invalid CID") from None

    load.note_request(1)
    try:
        # Only the generated caller ID (ANI) is checked. The DNIS from ``cid`` is used solely
        # to bias generation and is never enqueued.
        number, _outcome = await generator.resolve(national, registry.numbers, max_attempts)
        return number
    except NoUsableNumber:
        raise HTTPException(status_code=503, detail="No usable number available") from None
    finally:
        load.note_request(-1)


async def _health(registry: Registry) -> PlainTextResponse:
    if not await registry.reports.ping():
        return PlainTextResponse("UNHEALTHY", status_code=503)
    return PlainTextResponse("OK")


@router.get("/health", response_class=PlainTextResponse)
async def health(registry: RegistryDep) -> PlainTextResponse:
    """Liveness plus readiness: fails when the database is unreachable."""
    return await _health(registry)


@router.get("/", response_class=PlainTextResponse)
async def root(registry: RegistryDep) -> PlainTextResponse:
    """Home page: same health check as /health."""
    return await _health(registry)
