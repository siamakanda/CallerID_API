"""``/generate`` and ``/health``: the caller-facing endpoints."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException
from fastapi.responses import PlainTextResponse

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
        raise HTTPException(status_code=400, detail="Invalid CID")

    load.note_request(1)
    try:
        # The DNIS is checked like any other number, but only queued if never seen before:
        # an existing verdict (whitelisted/excluded/failed) is never reset.
        await registry.numbers.enqueue_if_new(national)
        number, _outcome = await generator.resolve(national, registry.numbers, max_attempts)
        return number
    except NoUsableNumber:
        raise HTTPException(status_code=503, detail="No usable number available")
    finally:
        load.note_request(-1)


@router.get("/health", response_class=PlainTextResponse)
async def health(registry: RegistryDep) -> PlainTextResponse:
    """Liveness plus readiness: fails when the database is unreachable."""
    if not await registry.reports.ping():
        return PlainTextResponse("UNHEALTHY", status_code=503)
    return PlainTextResponse("OK")


@router.get("/", response_class=PlainTextResponse)
async def root(registry: RegistryDep) -> PlainTextResponse:
    """Home page: same health check as /health."""
    return await health(registry)
