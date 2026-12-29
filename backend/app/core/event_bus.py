"""In-process asynchronous event bus for presence/tool/avatar/eco events.

Handlers may be synchronous or asynchronous.  A handler failure is logged and
isolated so one subscriber cannot break delivery to the others.  The wildcard
subscription ``"*"`` receives every published event.

The :class:`Event` envelope matches the WebSocket framing contract in
``docs/03_API_AND_WS_CONTRACT.md``: ``type``, ISO-8601 ``ts`` and ``payload``.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final

logger = logging.getLogger(__name__)

WILDCARD: Final[str] = "*"

EventHandler = Callable[["Event"], Awaitable[None] | None]


class EventBusError(RuntimeError):
    """Base exception for event bus failures."""


class EventBusClosedError(EventBusError):
    """Raised when publishing to a closed bus."""


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


@dataclass(frozen=True, slots=True)
class Event:
    """Immutable envelope delivered to subscribers."""

    type: str
    payload: dict[str, Any] = field(default_factory=dict)
    ts: str = field(default_factory=_utc_now_iso)

    def to_wire(self) -> dict[str, Any]:
        """Return the JSON-serialisable WebSocket frame."""
        return {"type": self.type, "ts": self.ts, "payload": dict(self.payload)}


class Subscription:
    """Handle returned by :meth:`EventBus.subscribe`."""

    __slots__ = ("_bus", "_event_type", "_handler", "_active")

    def __init__(
        self,
        bus: EventBus,
        event_type: str,
        handler: EventHandler,
    ) -> None:
        self._bus = bus
        self._event_type = event_type
        self._handler = handler
        self._active = True

    @property
    def active(self) -> bool:
        return self._active

    def cancel(self) -> None:
        if self._active:
            self._bus._remove_handler(self._event_type, self._handler)
            self._active = False

    def __enter__(self) -> Subscription:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        del exc_type, exc, tb
        self.cancel()


class EventBus:
    """Fan-out event bus for one process/event loop."""

    def __init__(self) -> None:
        self._handlers: dict[str, list[EventHandler]] = defaultdict(list)
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed

    def subscribe(
        self,
        event_type: str,
        handler: EventHandler,
    ) -> Subscription:
        """Register a handler for an event type (or ``"*"``)."""
        if self._closed:
            raise EventBusClosedError("event bus is closed")
        if not isinstance(event_type, str) or not event_type.strip():
            raise ValueError("event_type must be a non-empty string")
        if not callable(handler):
            raise TypeError("handler must be callable")
        self._handlers[event_type].append(handler)
        return Subscription(self, event_type, handler)

    def on(
        self,
        event_type: str,
    ) -> Callable[[EventHandler], EventHandler]:
        """Decorator form of :meth:`subscribe`."""

        def decorator(handler: EventHandler) -> EventHandler:
            self.subscribe(event_type, handler)
            return handler

        return decorator

    def unsubscribe(self, event_type: str, handler: EventHandler) -> bool:
        """Remove one matching handler; return whether it was found."""
        return self._remove_handler(event_type, handler)

    def listener_count(self, event_type: str | None = None) -> int:
        if event_type is None:
            return sum(len(items) for items in self._handlers.values())
        return len(self._handlers.get(event_type, ()))

    async def publish(
        self,
        event_type: str,
        payload: Mapping[str, Any] | None = None,
    ) -> Event:
        """Deliver an event to matching exact and wildcard subscribers."""
        if self._closed:
            raise EventBusClosedError("event bus is closed")
        if not isinstance(event_type, str) or not event_type.strip():
            raise ValueError("event_type must be a non-empty string")
        if payload is None:
            payload_dict: dict[str, Any] = {}
        elif isinstance(payload, Mapping):
            payload_dict = dict(payload)
        else:
            raise TypeError("event payload must be a mapping or None")

        event = Event(type=event_type, payload=payload_dict)
        handlers = list(self._handlers.get(event_type, ()))
        if event_type != WILDCARD:
            handlers.extend(self._handlers.get(WILDCARD, ()))
        if not handlers:
            return event

        results = await asyncio.gather(
            *(self._invoke(handler, event) for handler in handlers),
            return_exceptions=True,
        )
        for handler, result in zip(handlers, results, strict=False):
            if isinstance(result, BaseException):
                handler_name = getattr(
                    handler,
                    "__qualname__",
                    type(handler).__name__,
                )
                logger.error(
                    "Event handler %s failed for %r: %s",
                    handler_name,
                    event_type,
                    result,
                    exc_info=(
                        type(result),
                        result,
                        result.__traceback__,
                    ),
                )
        return event

    async def emit(
        self,
        event_type: str,
        payload: Mapping[str, Any] | None = None,
    ) -> Event:
        """Alias for :meth:`publish`."""
        return await self.publish(event_type, payload)

    def clear(self) -> None:
        """Remove all subscribers without closing the bus."""
        self._handlers.clear()

    def close(self) -> None:
        """Close the bus and drop all subscribers (idempotent)."""
        self._closed = True
        self.clear()

    async def aclose(self) -> None:
        """Async close alias for lifespan cleanup."""
        self.close()

    @staticmethod
    async def _invoke(handler: EventHandler, event: Event) -> None:
        result = handler(event)
        if inspect.isawaitable(result):
            await result

    def _remove_handler(self, event_type: str, handler: EventHandler) -> bool:
        handlers = self._handlers.get(event_type)
        if not handlers:
            return False
        for index, candidate in enumerate(handlers):
            if candidate is handler or candidate == handler:
                del handlers[index]
                if not handlers:
                    self._handlers.pop(event_type, None)
                return True
        return False
