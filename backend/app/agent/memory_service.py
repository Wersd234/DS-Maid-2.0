"""Two-layer memory: short-term dialogue window and long-term memories.

The short-term layer reads the most recent ``messages`` rows for a session.
The long-term layer reads enabled ``memories`` rows ordered by importance and
recency.  Both layers live in SQLite so Web, voice and IM channels share one
main conversation line.
"""

from __future__ import annotations

import logging
import os
import uuid
from collections.abc import Callable
from datetime import datetime
from typing import Any, Final
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.core.database import Database

logger = logging.getLogger(__name__)

MEMORY_CATEGORIES: Final[tuple[str, ...]] = (
    "preference",
    "habit",
    "fact",
    "schedule_note",
)
_ALLOWED_MEMORY_CATEGORIES: Final[frozenset[str]] = frozenset(
    MEMORY_CATEGORIES
)
MIN_IMPORTANCE: Final[int] = 1
MAX_IMPORTANCE: Final[int] = 5
DEFAULT_IMPORTANCE: Final[int] = 3
DEFAULT_MAX_CONTEXT_MESSAGES: Final[int] = 20
DEFAULT_TOP_MEMORIES: Final[int] = 10
MAX_SEARCH_LIMIT: Final[int] = 50


def _escape_like(value: str) -> str:
    """Escape ``%``/``_``/``\\`` for ``LIKE ... ESCAPE '\\'``."""
    return (
        value.replace("\\", "\\\\")
        .replace("%", "\\%")
        .replace("_", "\\_")
    )


class MemoryService:
    """SQLite-backed memory service used by the orchestrator and tools."""

    def __init__(
        self,
        db: Database,
        *,
        max_context_messages: int = DEFAULT_MAX_CONTEXT_MESSAGES,
        top_memories: int = DEFAULT_TOP_MEMORIES,
        timezone: str | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.db = db
        self.max_context_messages = max(1, int(max_context_messages))
        self.top_memories = max(1, int(top_memories))
        self._now_fn = now_fn
        if timezone is None:
            timezone = os.getenv("TZ", "UTC")
        try:
            self._tzinfo: ZoneInfo | None = (
                ZoneInfo(timezone) if timezone else None
            )
        except (ZoneInfoNotFoundError, ValueError):
            logger.warning(
                "Unknown memory timezone %r; falling back to local time",
                timezone,
            )
            self._tzinfo = None

    # ------------------------------------------------------------------
    # Time helpers
    # ------------------------------------------------------------------
    def _now(self) -> datetime:
        if self._now_fn is not None:
            now = self._now_fn()
        elif self._tzinfo is not None:
            now = datetime.now(self._tzinfo)
        else:
            now = datetime.now().astimezone()
        if now.tzinfo is None:
            now = (
                now.replace(tzinfo=self._tzinfo)
                if self._tzinfo is not None
                else now.astimezone()
            )
        elif self._tzinfo is not None:
            now = now.astimezone(self._tzinfo)
        return now

    def _iso_now(self) -> str:
        return self._now().isoformat(timespec="seconds")

    # ------------------------------------------------------------------
    # Short-term dialogue window
    # ------------------------------------------------------------------
    async def get_recent_messages(
        self,
        session_id: str = "main",
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Return the newest ``limit`` messages in chronological order."""
        session = session_id.strip() if isinstance(session_id, str) else ""
        if not session:
            session = "main"
        resolved_limit = (
            self.max_context_messages if limit is None else max(0, int(limit))
        )
        if resolved_limit <= 0:
            return []
        rows = await self.db.fetchall(
            "SELECT id, session_id, channel, role, content, clean_text, "
            "mood, action, tool_calls_json, tool_call_id, tool_name, "
            "created_at FROM messages WHERE session_id = ? "
            "ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (session, resolved_limit),
        )
        return [dict(row) for row in reversed(rows)]

    async def get_context(
        self,
        session_id: str = "main",
        max_context_messages: int | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Return ``(recent_messages, enabled_memories)`` for one turn."""
        messages = await self.get_recent_messages(
            session_id,
            limit=max_context_messages,
        )
        memories = await self.get_enabled_memories()
        return messages, memories

    # ------------------------------------------------------------------
    # Long-term memories
    # ------------------------------------------------------------------
    @staticmethod
    def _row_to_memory(row: Any) -> dict[str, Any]:
        return {
            "id": row["id"],
            "category": row["category"],
            "content": row["content"],
            "importance": int(row["importance"]),
            "source_channel": row["source_channel"],
            "enabled": bool(row["enabled"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    async def get_enabled_memories(
        self,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Enabled memories ordered by ``importance DESC, updated_at DESC``."""
        resolved_limit = (
            self.top_memories if limit is None else max(0, int(limit))
        )
        if resolved_limit <= 0:
            return []
        rows = await self.db.fetchall(
            "SELECT id, category, content, importance, source_channel, "
            "enabled, created_at, updated_at FROM memories "
            "WHERE enabled = 1 "
            "ORDER BY importance DESC, updated_at DESC, created_at DESC "
            "LIMIT ?",
            (resolved_limit,),
        )
        return [self._row_to_memory(row) for row in rows]

    async def list_memories(
        self,
        *,
        include_disabled: bool = True,
    ) -> list[dict[str, Any]]:
        clause = "" if include_disabled else "WHERE enabled = 1 "
        rows = await self.db.fetchall(
            "SELECT id, category, content, importance, source_channel, "
            "enabled, created_at, updated_at FROM memories "
            f"{clause}"
            "ORDER BY importance DESC, updated_at DESC, created_at DESC"
        )
        return [self._row_to_memory(row) for row in rows]

    async def get_memory(self, memory_id: str) -> dict[str, Any] | None:
        row = await self.db.fetchone(
            "SELECT id, category, content, importance, source_channel, "
            "enabled, created_at, updated_at FROM memories WHERE id = ?",
            (memory_id,),
        )
        return self._row_to_memory(row) if row is not None else None

    async def save_memory(
        self,
        category: str,
        content: str,
        importance: int = DEFAULT_IMPORTANCE,
        source_channel: str = "manual",
    ) -> dict[str, Any]:
        """Insert a new enabled long-term memory."""
        normalized_category = self._validate_category(category)
        normalized_content = self._validate_content(content)
        normalized_importance = self._validate_importance(importance)
        normalized_source = source_channel.strip() if isinstance(
            source_channel, str
        ) else ""
        if not normalized_source:
            normalized_source = "manual"

        memory_id = str(uuid.uuid4())
        now = self._iso_now()
        await self.db.execute(
            "INSERT INTO memories "
            "(id, category, content, importance, source_channel, enabled, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, 1, ?, ?)",
            (
                memory_id,
                normalized_category,
                normalized_content,
                normalized_importance,
                normalized_source,
                now,
                now,
            ),
        )
        return {
            "id": memory_id,
            "category": normalized_category,
            "content": normalized_content,
            "importance": normalized_importance,
            "source_channel": normalized_source,
            "enabled": True,
            "created_at": now,
            "updated_at": now,
        }

    async def update_memory(
        self,
        memory_id: str,
        *,
        category: str | None = None,
        content: str | None = None,
        importance: int | None = None,
        enabled: bool | None = None,
    ) -> dict[str, Any] | None:
        existing = await self.get_memory(memory_id)
        if existing is None:
            return None
        fields: dict[str, Any] = {}
        if category is not None:
            fields["category"] = self._validate_category(category)
        if content is not None:
            fields["content"] = self._validate_content(content)
        if importance is not None:
            fields["importance"] = self._validate_importance(importance)
        if enabled is not None:
            fields["enabled"] = 1 if enabled else 0
        if not fields:
            return existing
        fields["updated_at"] = self._iso_now()
        assignments = ", ".join(f"{column} = ?" for column in fields)
        await self.db.execute(
            f"UPDATE memories SET {assignments} WHERE id = ?",
            (*fields.values(), memory_id),
        )
        return await self.get_memory(memory_id)

    async def set_memory_enabled(
        self,
        memory_id: str,
        enabled: bool,
    ) -> dict[str, Any] | None:
        return await self.update_memory(memory_id, enabled=enabled)

    async def delete_memory(self, memory_id: str) -> bool:
        cursor = await self.db.execute(
            "DELETE FROM memories WHERE id = ?",
            (memory_id,),
        )
        try:
            return cursor.rowcount > 0
        finally:
            await cursor.close()

    async def search_memories(
        self,
        query: str,
        limit: int = DEFAULT_TOP_MEMORIES,
        *,
        include_disabled: bool = False,
    ) -> list[dict[str, Any]]:
        """Keyword-match memories by content or category."""
        normalized = query.strip() if isinstance(query, str) else ""
        if not normalized:
            return []
        resolved_limit = max(1, min(int(limit), MAX_SEARCH_LIMIT))
        pattern = f"%{_escape_like(normalized)}%"
        enabled_clause = "" if include_disabled else "enabled = 1 AND "
        rows = await self.db.fetchall(
            "SELECT id, category, content, importance, source_channel, "
            "enabled, created_at, updated_at FROM memories "
            f"WHERE {enabled_clause}"
            "(content LIKE ? ESCAPE '\\' OR category LIKE ? ESCAPE '\\') "
            "ORDER BY importance DESC, updated_at DESC, created_at DESC "
            "LIMIT ?",
            (pattern, pattern, resolved_limit),
        )
        return [self._row_to_memory(row) for row in rows]

    async def forget_memory(self, memory_id_or_keyword: str) -> dict[str, Any]:
        """Delete by exact id, otherwise disable all keyword matches."""
        key = memory_id_or_keyword.strip() if isinstance(
            memory_id_or_keyword, str
        ) else ""
        if not key:
            raise ValueError("memory_id_or_keyword must not be empty")

        exact = await self.db.fetchone(
            "SELECT id FROM memories WHERE id = ?",
            (key,),
        )
        if exact is not None:
            deleted = await self.delete_memory(key)
            return {
                "status": "ok",
                "mode": "delete",
                "deleted": 1 if deleted else 0,
                "disabled": 0,
                "forgotten": [key] if deleted else [],
            }

        pattern = f"%{_escape_like(key)}%"
        matching = await self.db.fetchall(
            "SELECT id FROM memories WHERE enabled = 1 AND "
            "(content LIKE ? ESCAPE '\\' OR category LIKE ? ESCAPE '\\') "
            "ORDER BY importance DESC, updated_at DESC",
            (pattern, pattern),
        )
        ids = [row["id"] for row in matching]
        if not ids:
            return {
                "status": "ok",
                "mode": "disable",
                "deleted": 0,
                "disabled": 0,
                "forgotten": [],
            }
        now = self._iso_now()
        placeholders = ", ".join("?" for _ in ids)
        await self.db.execute(
            f"UPDATE memories SET enabled = 0, updated_at = ? "
            f"WHERE id IN ({placeholders})",
            (now, *ids),
        )
        return {
            "status": "ok",
            "mode": "disable",
            "deleted": 0,
            "disabled": len(ids),
            "forgotten": ids,
        }

    @staticmethod
    def format_memory_context(
        memories: list[dict[str, Any]],
    ) -> list[str]:
        """Format enabled memories for injection into the system prompt."""
        lines: list[str] = []
        for memory in memories:
            content = str(memory.get("content", "")).strip()
            if not content:
                continue
            category = str(memory.get("category", "fact"))
            importance = memory.get("importance", DEFAULT_IMPORTANCE)
            lines.append(f"[{category}|重要度{importance}] {content}")
        return lines

    # ------------------------------------------------------------------
    # Validation helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _validate_category(category: str) -> str:
        normalized = category.strip().lower() if isinstance(
            category, str
        ) else ""
        if normalized not in _ALLOWED_MEMORY_CATEGORIES:
            raise ValueError(
                f"invalid memory category {category!r}; expected one of "
                f"{sorted(_ALLOWED_MEMORY_CATEGORIES)!r}"
            )
        return normalized

    @staticmethod
    def _validate_content(content: str) -> str:
        if not isinstance(content, str) or not content.strip():
            raise ValueError("memory content must be a non-empty string")
        return content.strip()

    @staticmethod
    def _validate_importance(importance: int) -> int:
        if isinstance(importance, bool):
            raise ValueError("importance must be an integer between 1 and 5")
        try:
            value = int(importance)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                "importance must be an integer between 1 and 5"
            ) from exc
        if not MIN_IMPORTANCE <= value <= MAX_IMPORTANCE:
            raise ValueError(
                f"importance must be between {MIN_IMPORTANCE} and "
                f"{MAX_IMPORTANCE}"
            )
        return value
