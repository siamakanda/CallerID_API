"""FastAPI dependencies.

Handlers declare what they need by type; these providers pull it from application state. This
keeps handlers free of ``request.app.state`` digging and makes their requirements explicit.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Request

from callerid.db.block_index import BlockIndex
from callerid.db.buffer import NumberBuffer
from callerid.db.registry import Registry
from callerid.generation.service import GenerationService
from callerid.http.auth import require_api_key
from callerid.loadmonitor import LoadMonitor
from callerid.settings import Settings

AuthRequired = Annotated[None, Depends(require_api_key)]


def get_settings(request: Request) -> Settings:
    return request.app.state.callerid.settings


def get_registry(request: Request) -> Registry:
    return request.app.state.callerid.registry


def get_generator(request: Request) -> GenerationService:
    return request.app.state.callerid.generator


def get_block_index(request: Request) -> BlockIndex:
    return request.app.state.callerid.block_index


def get_buffer(request: Request) -> NumberBuffer:
    return request.app.state.callerid.buffer


def get_load_monitor(request: Request) -> LoadMonitor:
    return request.app.state.callerid.load


def get_max_generate_attempts(settings: SettingsDep) -> int:
    return settings.max_generate_attempts


SettingsDep = Annotated[Settings, Depends(get_settings)]
RegistryDep = Annotated[Registry, Depends(get_registry)]
GeneratorDep = Annotated[GenerationService, Depends(get_generator)]
BlockIndexDep = Annotated[BlockIndex, Depends(get_block_index)]
BufferDep = Annotated[NumberBuffer, Depends(get_buffer)]
LoadDep = Annotated[LoadMonitor, Depends(get_load_monitor)]
MaxAttemptsDep = Annotated[int, Depends(get_max_generate_attempts)]
