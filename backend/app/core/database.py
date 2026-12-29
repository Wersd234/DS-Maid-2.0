"""SQLite persistence layer with automatic schema migration.

The database schema follows ``docs/02_BACKEND_SPEC.md`` section 1: six tables
for settings, plugins, chat messages, tool audit logs, memories and proactive
state.  A single ``aiosqlite`` connection is shared by the process.  SQLite is
opened in autocommit mode; callers that need a multi-statement atomic unit use
:meth:`Database.transaction`.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Final

import aiosqlite

logger = logging.getLogger(__name__)

DATABASE_DIRNAME: Final[str] = "db"
DATABASE_FILENAME: Final[str] = "maid.db"
SCHEMA_VERSION: Final[int] = 1


class DatabaseError(RuntimeError):
    """Base exception for database infrastructure failures."""


class DatabaseNotInitialisedError(DatabaseError):
    """Raised when a query is issued before :meth:`Database.initialize`."""


class DatabaseSchemaError(DatabaseError):
    """Raised when the on-disk schema is newer than this code understands."""


class DatabaseTransactionError(DatabaseError):
    """Raised for unsupported transaction usage."""


_MIGRATION_1_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS app_settings (
        section         TEXT PRIMARY KEY,
        config_json     TEXT NOT NULL,
        updated_at      TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS plugin_configs (
        plugin_id       TEXT PRIMARY KEY,
        plugin_type     TEXT NOT NULL,
        enabled         INTEGER NOT NULL DEFAULT 0,
        risk_overrides  TEXT NOT NULL DEFAULT '{}',
        config_json     TEXT NOT NULL DEFAULT '{}',
        updated_at      TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS messages (
        id              TEXT PRIMARY KEY,
        session_id      TEXT NOT NULL DEFAULT 'main',
        channel         TEXT NOT NULL,
        role            TEXT NOT NULL,
        content         TEXT NOT NULL,
        clean_text      TEXT,
        mood            TEXT,
        action          TEXT,
        tool_calls_json TEXT,
        tool_call_id    TEXT,
        tool_name       TEXT,
        created_at      TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_messages_session_time
        ON messages(session_id, created_at DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS tool_audit_logs (
        id              TEXT PRIMARY KEY,
        tool_name       TEXT NOT NULL,
        plugin_id       TEXT NOT NULL,
        risk_level      TEXT NOT NULL,
        arguments_json  TEXT NOT NULL,
        status          TEXT NOT NULL,
        result_summary  TEXT,
        error_message   TEXT,
        duration_ms     INTEGER,
        created_at      TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_tool_audit_time
        ON tool_audit_logs(created_at DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS memories (
        id              TEXT PRIMARY KEY,
        category        TEXT NOT NULL,
        content         TEXT NOT NULL,
        importance      INTEGER NOT NULL DEFAULT 3,
        source_channel  TEXT NOT NULL DEFAULT 'manual',
        enabled         INTEGER NOT NULL DEFAULT 1,
        created_at      TEXT NOT NULL,
        updated_at      TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS proactive_state (
        key             TEXT PRIMARY KEY,
        value_text      TEXT NOT NULL,
        updated_at      TEXT NOT NULL
    )
    """,
)

# Future schema changes can append a new ``(version, statements)`` tuple.  Each
# migration must remain idempotent because a crash between statements can leave
# a partially applied version behind.
MIGRATIONS: Final[tuple[tuple[int, tuple[str, ...]], ...]] = (
    (SCHEMA_VERSION, _MIGRATION_1_STATEMENTS),
)


def database_path(data_dir: str | Path, filename: str = DATABASE_FILENAME) -> Path:
    """Return the database path under a runtime ``data_dir``."""
    return Path(data_dir) / DATABASE_DIRNAME / filename


class Database:
    """A small async wrapper around one SQLite connection."""

    def __init__(self, db_path: str | Path) -> None:
        self._path = Path(db_path)
        self._connection: aiosqlite.Connection | None = None
        self._transaction_lock = asyncio.Lock()
        self._transaction_owner: asyncio.Task[Any] | None = None

    @property
    def path(self) -> Path:
        """Filesystem path of the SQLite database."""
        return self._path

    @property
    def connection(self) -> aiosqlite.Connection:
        """Return the live connection or raise if initialization has not run."""
        if self._connection is None:
            raise DatabaseNotInitialisedError(
                "Database.initialize() must be awaited before using the database"
            )
        return self._connection

    @property
    def connected(self) -> bool:
        return self._connection is not None

    @property
    def closed(self) -> bool:
        return self._connection is None

    async def connect(self) -> aiosqlite.Connection:
        """Open the connection and apply per-connection pragmas."""
        if self._connection is not None:
            return self._connection

        self._path.parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(
            self._path,
            isolation_level=None,
            timeout=5.0,
        )
        try:
            conn.row_factory = aiosqlite.Row
            await self._apply_pragmas(conn)
        except BaseException:
            await conn.close()
            raise

        self._connection = conn
        return conn

    async def initialize(self) -> None:
        """Open the database and run all pending schema migrations.

        The operation is idempotent and safe to call more than once.  Any
        failure closes the connection so a broken startup does not leak an
        open SQLite handle.
        """
        try:
            conn = await self.connect()
            current = await self._read_user_version(conn)
            if current > SCHEMA_VERSION:
                raise DatabaseSchemaError(
                    f"database schema version {current} is newer than supported "
                    f"version {SCHEMA_VERSION}"
                )

            for version, statements in MIGRATIONS:
                if version <= current:
                    continue
                async with self.transaction():
                    for statement in statements:
                        await conn.execute(statement)
                    await conn.execute(f"PRAGMA user_version = {version}")
                current = version
        except BaseException:
            await self.close()
            raise

        logger.info(
            "SQLite schema ready at version %d (%s)",
            current,
            self._path.name,
        )

    async def close(self) -> None:
        """Close the connection.  Safe to call repeatedly."""
        conn = self._connection
        self._connection = None
        if conn is not None:
            await conn.close()

    async def execute(self, sql: str, parameters: Any = ()) -> aiosqlite.Cursor:
        """Execute one statement (autocommit unless inside a transaction)."""
        return await self.connection.execute(sql, parameters)

    async def executemany(
        self, sql: str, parameters: Any
    ) -> aiosqlite.Cursor:
        return await self.connection.executemany(sql, parameters)

    async def fetchone(
        self, sql: str, parameters: Any = ()
    ) -> aiosqlite.Row | None:
        cursor = await self.execute(sql, parameters)
        try:
            return await cursor.fetchone()
        finally:
            await cursor.close()

    async def fetchall(
        self, sql: str, parameters: Any = ()
    ) -> list[aiosqlite.Row]:
        cursor = await self.execute(sql, parameters)
        try:
            return list(await cursor.fetchall())
        finally:
            await cursor.close()

    async def fetchval(self, sql: str, parameters: Any = ()) -> Any:
        row = await self.fetchone(sql, parameters)
        return row[0] if row is not None else None

    async def commit(self) -> None:
        """Commit explicitly (kept for callers that manage transactions)."""
        await self.connection.commit()

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[aiosqlite.Connection]:
        """Run a block atomically using ``BEGIN IMMEDIATE``.

        Nested transactions on the same task are rejected instead of silently
        sharing the same connection.  Concurrent tasks wait for the lock.
        """
        conn = self.connection
        current_task = asyncio.current_task()
        if self._transaction_owner is current_task:
            raise DatabaseTransactionError("nested transactions are not supported")

        async with self._transaction_lock:
            self._transaction_owner = current_task
            try:
                await conn.execute("BEGIN IMMEDIATE")
                try:
                    yield conn
                except BaseException:
                    await conn.execute("ROLLBACK")
                    raise
                else:
                    await conn.execute("COMMIT")
            finally:
                self._transaction_owner = None

    @staticmethod
    async def _apply_pragmas(conn: aiosqlite.Connection) -> None:
        # WAL is persistent on the database file; foreign_keys and busy_timeout
        # are per-connection.  Fetching the cursor ensures PRAGMAs are drained
        # before another statement is issued.
        for pragma in (
            "PRAGMA journal_mode = WAL",
            "PRAGMA synchronous = NORMAL",
            "PRAGMA foreign_keys = ON",
            "PRAGMA busy_timeout = 5000",
        ):
            cursor = await conn.execute(pragma)
            try:
                await cursor.fetchone()
            finally:
                await cursor.close()

    @staticmethod
    async def _read_user_version(conn: aiosqlite.Connection) -> int:
        cursor = await conn.execute("PRAGMA user_version")
        try:
            row = await cursor.fetchone()
        finally:
            await cursor.close()
        return int(row[0]) if row is not None else 0
