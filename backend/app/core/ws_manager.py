"""WebSocket connection registry with client-aware eco-mode tracking.

Each connected client carries its own ``eco_mode`` (``active`` or
``eco_sleep``).  ``has_active_visual_clients()`` is the single source of truth
used by :class:`app.agent.idle_ai.IdleAI`: when every client is sleeping or
disconnected, idle animation ticks are skipped entirely.

All outgoing frames follow ``docs/03_API_AND_WS_CONTRACT.md`` section 3:
``{"type": ..., "ts": ..., "payload": ...}``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final, Literal

from app.core.event_bus import EventBus, Subscription

logger = logging.getLogger(__name__)

EcoMode = Literal["active", "eco_sleep"]
ECO_MODES: Final[frozenset[str]] = frozenset({"active", "eco_sleep"})
DEFAULT_SEND_TIMEOUT_S: Final[float] = 2.0


def utc_now_iso() -> str:
    """Return a timezone-aware ISO-8601 timestamp."""
    return datetime.now(UTC).isoformat(timespec="milliseconds")


@dataclass(slots=True)
class WSClient:
    """State tracked for one WebSocket client."""

    client_id: str
    websocket: Any
    render_mode: str = "live2d"
    eco_mode: EcoMode = "active"
    eco_reason: str | None = None
    connected_at: str = field(default_factory=utc_now_iso)
    audio_playing: bool = False
    audio_message_id: str | None = None
    send_lock: asyncio.Lock = field(
        default_factory=asyncio.Lock,
        repr=False,
        compare=False,
    )


@dataclass(frozen=True, slots=True)
class _Frame:
    event_type: str
    payload: dict[str, Any]
    ts: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "type": self.event_type,
            "ts": self.ts,
            "payload": self.payload,
        }

    def wire(self) -> str:
        return json.dumps(
            self.as_dict(),
            ensure_ascii=False,
            separators=(",", ":"),
        )


class WSManager:
    """Manage WebSocket clients and broadcast contract frames."""

    def __init__(
        self,
        *,
        send_timeout_s: float = DEFAULT_SEND_TIMEOUT_S,
    ) -> None:
        self._clients: dict[str, WSClient] = {}
        self._lock = asyncio.Lock()
        self._send_timeout_s = send_timeout_s

    # ------------------------------------------------------------------
    # Connection lifecycle
    # ------------------------------------------------------------------
    async def connect(
        self,
        websocket: Any,
        client_id: str | None = None,
        render_mode: str = "live2d",
        eco_mode: str = "active",
    ) -> WSClient:
        """Register a newly accepted WebSocket connection."""
        normalized_mode = self._validate_eco_mode(eco_mode)
        normalized_id = (
            client_id.strip()
            if isinstance(client_id, str) and client_id.strip()
            else uuid.uuid4().hex
        )
        client = WSClient(
            client_id=normalized_id,
            websocket=websocket,
            render_mode=render_mode or "live2d",
            eco_mode=normalized_mode,
        )
        async with self._lock:
            if normalized_id in self._clients:
                logger.debug(
                    "Replacing existing WebSocket client %s",
                    normalized_id,
                )
            self._clients[normalized_id] = client
        return client

    async def apply_hello(
        self,
        client_id: str,
        payload: Mapping[str, Any],
    ) -> WSClient | None:
        """Apply ``client.hello`` state and optionally rename the client."""
        if not isinstance(payload, Mapping):
            raise ValueError("client.hello payload must be an object")
        new_id = payload.get("client_id")
        render_mode = payload.get("render_mode")
        eco_mode = payload.get("eco_mode")

        async with self._lock:
            client = self._clients.pop(client_id, None)
            if client is None:
                return None
            if isinstance(new_id, str) and new_id.strip():
                candidate = new_id.strip()
                if candidate != client.client_id:
                    previous = self._clients.pop(candidate, None)
                    if previous is not None and previous is not client:
                        logger.debug(
                            "Client id %s was already connected; replacing it",
                            candidate,
                        )
                    client.client_id = candidate
            if isinstance(render_mode, str) and render_mode.strip():
                normalized_render_mode = render_mode.strip()
                client.render_mode = (
                    "live2d"
                    if normalized_render_mode == "vrm"
                    else normalized_render_mode
                )
            if eco_mode is not None:
                client.eco_mode = self._validate_eco_mode(eco_mode)
            self._clients[client.client_id] = client
            return client

    async def disconnect(self, client_id: str) -> bool:
        """Remove a client and return whether it existed."""
        async with self._lock:
            return self._clients.pop(client_id, None) is not None

    async def close_all(self, *, code: int = 1001) -> None:
        """Close every connected WebSocket (used during shutdown)."""
        async with self._lock:
            clients = list(self._clients.values())
            self._clients.clear()
        for client in clients:
            close = getattr(client.websocket, "close", None)
            if close is None:
                continue
            try:
                result = close(code=code)
                if asyncio.iscoroutine(result):
                    await result
            except Exception as exc:  # pragma: no cover - socket edge cases
                logger.debug("Failed to close WebSocket %s: %s", client.client_id, exc)

    # ------------------------------------------------------------------
    # Client state
    # ------------------------------------------------------------------
    async def set_eco_mode(
        self,
        client_id: str,
        eco_mode: str,
        reason: str | None = None,
    ) -> WSClient | None:
        """Update a client's eco mode after ``client.eco_state``."""
        normalized_mode = self._validate_eco_mode(eco_mode)
        async with self._lock:
            client = self._clients.get(client_id)
            if client is None:
                return None
            client.eco_mode = normalized_mode
            client.eco_reason = reason
            return client

    async def set_audio_playback(
        self,
        client_id: str,
        playing: bool,
        message_id: str | None = None,
    ) -> WSClient | None:
        """Track ``audio.playback_state`` for echo gating in later tasks."""
        async with self._lock:
            client = self._clients.get(client_id)
            if client is None:
                return None
            client.audio_playing = bool(playing)
            client.audio_message_id = message_id if playing else None
            return client

    async def clear_audio_playback(self, client_id: str) -> WSClient | None:
        """Stop TTS playback tracking for one client."""
        return await self.set_audio_playback(client_id, False)

    def is_tts_playing(self) -> bool:
        """Return whether any connected client is currently playing TTS."""
        return any(client.audio_playing for client in self._clients.values())

    def get_client(self, client_id: str) -> WSClient | None:
        return self._clients.get(client_id)

    @property
    def clients(self) -> dict[str, WSClient]:
        """Snapshot of connected clients."""
        return dict(self._clients)

    @property
    def client_count(self) -> int:
        return len(self._clients)

    @property
    def active_visual_clients(self) -> int:
        """Number of connected clients that are not eco-sleeping."""
        return sum(
            1 for client in self._clients.values()
            if client.eco_mode == "active"
        )

    def has_active_visual_clients(self) -> bool:
        """True when at least one client can render avatar updates."""
        return any(client.eco_mode == "active" for client in self._clients.values())

    # ------------------------------------------------------------------
    # Frame delivery
    # ------------------------------------------------------------------
    @staticmethod
    def _validate_eco_mode(eco_mode: Any) -> EcoMode:
        if not isinstance(eco_mode, str) or eco_mode not in ECO_MODES:
            raise ValueError(
                "eco_mode must be 'active' or 'eco_sleep'"
            )
        return eco_mode  # type: ignore[return-value]

    @staticmethod
    def _frame(
        event_type: str,
        payload: Mapping[str, Any] | None,
    ) -> _Frame:
        if not isinstance(event_type, str) or not event_type.strip():
            raise ValueError("event_type must be a non-empty string")
        if payload is None:
            data: dict[str, Any] = {}
        elif isinstance(payload, Mapping):
            data = dict(payload)
        else:
            raise TypeError("payload must be a mapping or None")
        return _Frame(event_type, data, utc_now_iso())

    async def _send_frame(self, client: WSClient, frame: _Frame) -> bool:
        try:
            async with client.send_lock:
                send_text = getattr(
                    client.websocket,
                    "send_text",
                    None,
                )
                if send_text is not None:
                    await asyncio.wait_for(
                        send_text(frame.wire()),
                        timeout=self._send_timeout_s,
                    )
                else:
                    send_json = getattr(
                        client.websocket,
                        "send_json",
                        None,
                    )
                    if send_json is None:
                        raise TypeError(
                            "websocket has neither send_text nor send_json"
                        )
                    await asyncio.wait_for(
                        send_json(frame.as_dict()),
                        timeout=self._send_timeout_s,
                    )
            return True
        except Exception as exc:
            logger.debug(
                "WebSocket send failed for client %s: %s",
                client.client_id,
                exc,
            )
            return False

    async def _drop_if_current(self, client: WSClient) -> None:
        async with self._lock:
            if self._clients.get(client.client_id) is client:
                self._clients.pop(client.client_id, None)

    async def send(
        self,
        client_id: str,
        event_type: str,
        payload: Mapping[str, Any] | None = None,
    ) -> bool:
        """Send one frame to a specific client."""
        frame = self._frame(event_type, payload)
        client = self._clients.get(client_id)
        if client is None:
            return False
        if await self._send_frame(client, frame):
            return True
        await self._drop_if_current(client)
        return False

    async def broadcast(
        self,
        event_type: str,
        payload: Mapping[str, Any] | None = None,
        *,
        active_only: bool = False,
    ) -> int:
        """Broadcast one frame; return how many clients received it."""
        frame = self._frame(event_type, payload)
        clients = list(self._clients.values())
        if active_only:
            clients = [
                client for client in clients
                if client.eco_mode == "active"
            ]
        if not clients:
            return 0
        results = await asyncio.gather(
            *(self._send_frame(client, frame) for client in clients),
        )
        sent = 0
        for client, ok in zip(clients, results, strict=True):
            if ok:
                sent += 1
            else:
                await self._drop_if_current(client)
        return sent

    async def broadcast_visual(
        self,
        event_type: str,
        payload: Mapping[str, Any] | None = None,
    ) -> int:
        """Broadcast only to clients whose eco mode is ``active``."""
        return await self.broadcast(
            event_type,
            payload,
            active_only=True,
        )

    def attach_event_bus(
        self,
        event_bus: EventBus,
        *,
        active_only: bool = False,
    ) -> Subscription:
        """Forward every event-bus event to connected clients."""
        async def handler(event: Any) -> None:
            await self.broadcast(
                event.type,
                event.payload,
                active_only=active_only,
            )

        return event_bus.subscribe("*", handler)
