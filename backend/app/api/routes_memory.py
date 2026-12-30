"""Long-term memory CRUD endpoints backed by ``MemoryService``."""

from __future__ import annotations

import logging
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from app.agent.memory_service import MemoryService

logger = logging.getLogger(__name__)
router = APIRouter(tags=["memory"])


class MemoryCreateRequest(BaseModel):
    """Body for ``POST /api/memories`` (contract section 2.7)."""

    model_config = ConfigDict(extra="forbid")

    category: str = Field(min_length=1)
    content: str = Field(min_length=1)
    importance: int = Field(default=3, ge=1, le=5)


class MemoryUpdateRequest(BaseModel):
    """Body for ``PUT /api/memories/{id}``."""

    model_config = ConfigDict(extra="forbid")

    category: str | None = Field(default=None, min_length=1)
    content: str | None = Field(default=None, min_length=1)
    importance: int | None = Field(default=None, ge=1, le=5)
    enabled: bool | None = None


def _service(request: Request) -> MemoryService:
    service = getattr(request.app.state, "memory_service", None)
    if service is None:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "MEMORY_SERVICE_UNAVAILABLE",
                "message": "长期记忆服务尚未就绪",
            },
        )
    return service


def _invalid_memory(exc: ValueError) -> HTTPException:
    return HTTPException(
        status_code=422,
        detail={
            "code": "MEMORY_INVALID",
            "message": "记忆条目校验失败",
            "detail": str(exc),
        },
    )


@router.get("/memories")
async def list_memories(
    request: Request,
    include_disabled: Annotated[bool, Query()] = True,
) -> dict[str, Any]:
    """Return all long-term memories (including disabled ones by default)."""
    service = _service(request)
    items = await service.list_memories(include_disabled=include_disabled)
    return {
        "items": items,
        "memories": items,
        "count": len(items),
    }


@router.post("/memories")
async def create_memory(
    request: Request,
    body: MemoryCreateRequest,
) -> dict[str, Any]:
    """Manually add one long-term memory entry."""
    service = _service(request)
    try:
        memory = await service.save_memory(
            body.category,
            body.content,
            importance=body.importance,
        )
    except ValueError as exc:
        raise _invalid_memory(exc) from exc
    return memory


@router.put("/memories/{memory_id}")
async def update_memory(
    request: Request,
    memory_id: str,
    body: MemoryUpdateRequest,
) -> dict[str, Any]:
    """Edit content, category, importance or enabled state of a memory."""
    service = _service(request)
    try:
        updated = await service.update_memory(
            memory_id,
            category=body.category,
            content=body.content,
            importance=body.importance,
            enabled=body.enabled,
        )
    except ValueError as exc:
        raise _invalid_memory(exc) from exc
    if updated is None:
        raise HTTPException(
            status_code=404,
            detail={
                "code": "MEMORY_NOT_FOUND",
                "message": "该记忆条目不存在",
            },
        )
    return updated


@router.delete("/memories/{memory_id}")
async def delete_memory(
    request: Request,
    memory_id: str,
) -> dict[str, Any]:
    """Delete one long-term memory entry."""
    service = _service(request)
    deleted = await service.delete_memory(memory_id)
    if not deleted:
        raise HTTPException(
            status_code=404,
            detail={
                "code": "MEMORY_NOT_FOUND",
                "message": "该记忆条目不存在",
            },
        )
    return {"id": memory_id, "deleted": True, "status": "ok"}
