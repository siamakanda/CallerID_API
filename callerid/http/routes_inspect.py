"""Read-only inspection endpoints for the registry's lists."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query

from callerid.http.deps import AuthRequired, LoadDep, RegistryDep
from callerid.statuses import EXCLUDED, FAILED, PENDING, WHITELISTED

router = APIRouter()

_LIMIT = Query(100, ge=1, le=500)
_OFFSET = Query(0, ge=0)


async def _page(registry, status: str, limit: int, offset: int) -> dict[str, Any]:
    return {"numbers": await registry.reports.list_numbers(status, limit, offset)}


@router.get("/stats")
async def stats(
    registry: RegistryDep,
    load: LoadDep,
    _auth: AuthRequired,
) -> dict[str, Any]:
    return {
        "counts": await registry.reports.counts(),
        "total_rows": await registry.reports.total_rows(),
        "load": load.snapshot(),
    }


@router.get("/whitelist")
async def whitelist(
    registry: RegistryDep,
    limit: int = _LIMIT,
    offset: int = _OFFSET,
    _auth: AuthRequired = None,
) -> dict[str, Any]:
    return await _page(registry, WHITELISTED, limit, offset)


@router.get("/excludelist")
async def excludelist(
    registry: RegistryDep,
    limit: int = _LIMIT,
    offset: int = _OFFSET,
    _auth: AuthRequired = None,
) -> dict[str, Any]:
    return await _page(registry, EXCLUDED, limit, offset)


@router.get("/pending")
async def pending(
    registry: RegistryDep,
    limit: int = _LIMIT,
    offset: int = _OFFSET,
    _auth: AuthRequired = None,
) -> dict[str, Any]:
    return await _page(registry, PENDING, limit, offset)


@router.get("/failed")
async def failed(
    registry: RegistryDep,
    limit: int = _LIMIT,
    offset: int = _OFFSET,
    _auth: AuthRequired = None,
) -> dict[str, Any]:
    return await _page(registry, FAILED, limit, offset)
