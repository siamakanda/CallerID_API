"""Read-only inspection endpoints for the registry's lists."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query

from callerid.http.deps import (
    AuthRequired,
    BlockIndexDep,
    BufferDep,
    LoadDep,
    RegistryDep,
)

router = APIRouter()

_LIMIT = Query(100, ge=1, le=500)
_OFFSET = Query(0, ge=0)


async def _page(registry, kind: str, limit: int, offset: int) -> dict[str, Any]:
    return {"numbers": await registry.reports.list_numbers(kind, limit, offset)}


@router.get("/stats")
async def stats(
    registry: RegistryDep,
    load: LoadDep,
    buffer: BufferDep,
    block_index: BlockIndexDep,
    _auth: AuthRequired,
) -> dict[str, Any]:
    return {
        "counts": await registry.reports.counts(),
        "total_rows": await registry.reports.total_rows(),
        "load": load.snapshot(),
        "buffer": buffer.snapshot(),
        "blocked_index": len(block_index),
    }


@router.get("/whitelist")
async def whitelist(
    registry: RegistryDep,
    _auth: AuthRequired,
    limit: int = _LIMIT,
    offset: int = _OFFSET,
) -> dict[str, Any]:
    return await _page(registry, "whitelisted", limit, offset)


@router.get("/excludelist")
async def excludelist(
    registry: RegistryDep,
    _auth: AuthRequired,
    limit: int = _LIMIT,
    offset: int = _OFFSET,
) -> dict[str, Any]:
    return await _page(registry, "excluded", limit, offset)


@router.get("/pending")
async def pending(
    registry: RegistryDep,
    _auth: AuthRequired,
    limit: int = _LIMIT,
    offset: int = _OFFSET,
) -> dict[str, Any]:
    return await _page(registry, "pending", limit, offset)


@router.get("/failed")
async def failed(
    registry: RegistryDep,
    _auth: AuthRequired,
    limit: int = _LIMIT,
    offset: int = _OFFSET,
) -> dict[str, Any]:
    return await _page(registry, "failed", limit, offset)


@router.get("/priority")
async def priority(
    registry: RegistryDep,
    _auth: AuthRequired,
    limit: int = _LIMIT,
    offset: int = _OFFSET,
) -> dict[str, Any]:
    return await _page(registry, "priority", limit, offset)
