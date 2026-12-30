"""Client-aware idle animation scheduler.

The idle loop emits semantic ``avatar.state`` frames every 25-45 seconds.
Before computing anything it checks
:meth:`app.core.ws_manager.WSManager.has_active_visual_clients`; if every
client is hidden, disconnected or in ``eco_sleep`` the tick is skipped and no
frame is emitted.
"""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Sequence
from typing import Any, Final

from app.core.ws_manager import WSManager

logger = logging.getLogger(__name__)

# (idle_target, mood, action) combinations from the avatar contract.
IDLE_CHOICES: Final[
    tuple[tuple[str, str, str], ...]
] = (
    ("window", "normal", "none"),
    ("table", "happy", "sit"),
    ("cabinet", "normal", "note"),
    ("bed", "sleepy", "sit"),
)


class IdleAI:
    """Periodic ambient movement for active visual clients."""

    def __init__(
        self,
        ws_manager: WSManager,
        *,
        interval_min: float = 25.0,
        interval_max: float = 45.0,
        rng: random.Random | None = None,
        choices: Sequence[tuple[str, str, str]] = IDLE_CHOICES,
    ) -> None:
        if interval_min <= 0 or interval_max <= 0:
            raise ValueError("idle intervals must be positive")
        if interval_min > interval_max:
            raise ValueError(
                "idle interval_min must not exceed interval_max"
            )
        if not choices:
            raise ValueError("idle choices must not be empty")
        self.ws_manager = ws_manager
        self.interval_min = float(interval_min)
        self.interval_max = float(interval_max)
        self._rng = rng or random.Random()
        self._choices = tuple(choices)
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self.skipped_ticks = 0
        self.emitted_ticks = 0
        self.last_payload: dict[str, Any] | None = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def run_once(self) -> dict[str, Any] | None:
        """Run one idle tick.

        The active-client check happens before any random choice or payload
        construction, so sleeping clients cause zero work and zero frames.
        """
        if not self.ws_manager.has_active_visual_clients():
            self.skipped_ticks += 1
            return None

        idle_target, mood, action = self._rng.choice(self._choices)
        payload: dict[str, Any] = {
            "mood": mood,
            "action": action,
            "speaking": False,
            "idle_target": idle_target,
        }
        broadcast_visual = getattr(
            self.ws_manager,
            "broadcast_visual",
            None,
        )
        if broadcast_visual is not None:
            sent = await broadcast_visual("avatar.state", payload)
        else:
            sent = await self.ws_manager.broadcast(
                "avatar.state",
                payload,
            )
        if sent is None or sent <= 0:
            self.skipped_ticks += 1
            return None
        self.emitted_ticks += 1
        self.last_payload = payload
        return payload

    async def tick(self) -> dict[str, Any] | None:
        """Alias for :meth:`run_once`."""
        return await self.run_once()

    async def run_forever(self) -> None:
        """Loop until :meth:`stop` is called."""
        while not self._stop_event.is_set():
            delay = self._rng.uniform(self.interval_min, self.interval_max)
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=delay,
                )
            except TimeoutError:
                try:
                    await self.run_once()
                except Exception as exc:  # pragma: no cover - defensive loop
                    logger.exception("IdleAI tick failed: %s", exc)
            else:
                break

    def start(self) -> None:
        """Start the background loop if it is not already running."""
        if self.running:
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(
            self.run_forever(),
            name="idle-ai",
        )

    async def stop(self) -> None:
        """Stop the background loop and wait for its cancellation."""
        self._stop_event.set()
        task = self._task
        self._task = None
        if task is None or task.done():
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
