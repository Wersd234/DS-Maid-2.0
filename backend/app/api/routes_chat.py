"""Chat history, REST fallback send and tool-confirmation endpoints."""

from __future__ import annotations

import logging
import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.database import Database

logger = logging.getLogger(__name__)
router = APIRouter(tags=["chat"])


class ChatSendRequest(BaseModel):
    """Body for ``POST /api/chat/send`` (contract section 2.2)."""

    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1)
    channel: Literal[
        "web_voice",
        "web_text",
        "im_discord",
        "im_qq",
        "proactive",
    ] = "web_voice"
    session_id: str = Field(default="main", min_length=1)
    enable_tts: bool = True

    @field_validator("text")
    @classmethod
    def _text_must_not_be_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("text must not be blank")
        return value


class ChatCancelRequest(BaseModel):
    """Body for ``POST /api/chat/cancel`` (optional)."""

    model_config = ConfigDict(extra="forbid")

    session_id: str = Field(default="main", min_length=1)
    message_id: str | None = None


class ToolConfirmRequest(BaseModel):
    """Body for ``POST /api/tools/confirm/{audit_id}``."""

    model_config = ConfigDict(extra="forbid")

    approved: bool


def _database(request: Request) -> Database:
    db = getattr(request.app.state, "db", None)
    if db is None:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "DATABASE_UNAVAILABLE",
                "message": "数据库尚未就绪",
            },
        )
    return db


def _history_item(row: Any) -> dict[str, Any]:
    return {
        "id": row["id"],
        "session_id": row["session_id"],
        "channel": row["channel"],
        "role": row["role"],
        "content": row["content"],
        "clean_text": row["clean_text"],
        "mood": row["mood"],
        "action": row["action"],
        "tool_name": row["tool_name"],
        "created_at": row["created_at"],
    }


@router.get("/chat/history")
async def get_chat_history(
    request: Request,
    session_id: Annotated[str, Query()] = "main",
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    before_id: Annotated[str | None, Query()] = None,
) -> dict[str, Any]:
    """Paginate unified main-line history (newest first)."""
    db = _database(request)
    sql = (
        "SELECT id, session_id, channel, role, content, clean_text, mood, "
        "action, tool_name, created_at FROM messages "
        "WHERE session_id = ?"
    )
    parameters: list[Any] = [session_id]
    if before_id:
        anchor = await db.fetchone(
            "SELECT created_at, rowid FROM messages WHERE id = ?",
            (before_id,),
        )
        if anchor is None:
            return {"items": [], "has_more": False}
        sql += (
            " AND (created_at < ? OR (created_at = ? AND rowid < ?))"
        )
        parameters.extend(
            [
                anchor["created_at"],
                anchor["created_at"],
                anchor["rowid"],
            ]
        )
    sql += " ORDER BY created_at DESC, rowid DESC LIMIT ?"
    parameters.append(limit + 1)
    rows = await db.fetchall(sql, tuple(parameters))
    has_more = len(rows) > limit
    rows = rows[:limit]
    return {
        "items": [_history_item(row) for row in rows],
        "has_more": has_more,
    }


@router.post("/chat/send")
async def send_chat_message(
    request: Request,
    body: ChatSendRequest,
) -> dict[str, str]:
    """Accept a fallback REST message and process it in the background."""
    orchestrator = getattr(request.app.state, "orchestrator", None)
    if orchestrator is None:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "ORCHESTRATOR_UNAVAILABLE",
                "message": "对话编排器尚未就绪",
            },
        )
    user_message_id = str(uuid.uuid4())
    try:
        orchestrator.schedule_user_message(
            body.text,
            body.channel,
            session_id=body.session_id,
            enable_tts=body.enable_tts,
            user_message_id=user_message_id,
        )
    except RuntimeError as exc:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "ORCHESTRATOR_UNAVAILABLE",
                "message": str(exc),
            },
        ) from exc
    return {"message_id": user_message_id, "status": "accepted"}


@router.post("/chat/cancel")
async def cancel_chat_generation(
    request: Request,
    body: ChatCancelRequest | None = None,
) -> dict[str, Any]:
    """Cancel the active generation for a session (REST fallback)."""
    orchestrator = getattr(request.app.state, "orchestrator", None)
    if orchestrator is None:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "ORCHESTRATOR_UNAVAILABLE",
                "message": "对话编排器尚未就绪",
            },
        )
    session_id = body.session_id if body is not None else "main"
    cancelled = orchestrator.cancel_current(session_id=session_id)
    response: dict[str, Any] = {
        "status": "cancelled" if cancelled else "idle",
        "session_id": session_id,
    }
    if body is not None and body.message_id is not None:
        response["message_id"] = body.message_id
    return response


@router.post("/tools/confirm/{audit_id}")
async def confirm_tool_call(
    request: Request,
    audit_id: str,
    body: ToolConfirmRequest,
) -> dict[str, str]:
    """Approve or reject a pending L3 tool call."""
    orchestrator = getattr(request.app.state, "orchestrator", None)
    if orchestrator is None:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "ORCHESTRATOR_UNAVAILABLE",
                "message": "对话编排器尚未就绪",
            },
        )
    status = await orchestrator.resolve_tool_confirmation(
        audit_id,
        body.approved,
    )
    if status is None:
        raise HTTPException(
            status_code=404,
            detail={
                "code": "TOOL_CONFIRMATION_NOT_FOUND",
                "message": "该工具确认请求不存在或已过期",
            },
        )
    return {"audit_id": audit_id, "status": status}


@router.get("/tools/logs")
async def get_tool_logs(
    request: Request,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
) -> dict[str, Any]:
    """Return the most recent tool audit records."""
    db = _database(request)
    rows = await db.fetchall(
        "SELECT id, tool_name, plugin_id, risk_level, arguments_json, "
        "status, result_summary, error_message, duration_ms, created_at "
        "FROM tool_audit_logs "
        "ORDER BY created_at DESC, rowid DESC LIMIT ?",
        (limit + 1,),
    )
    has_more = len(rows) > limit
    rows = rows[:limit]
    items = [dict(row) for row in rows]
    return {
        "items": items,
        "count": len(items),
        "has_more": has_more,
    }
