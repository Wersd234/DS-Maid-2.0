"""OpenAI-compatible LLM client with streaming tool-call deltas.

The client is deliberately thin: it normalises OpenAI-compatible streaming
chunks into :class:`LLMDelta` events and translates transport failures into
stable domain errors.  Tests can inject a fake client object exposing
``chat.completions.create`` without touching the network.
"""

from __future__ import annotations

import inspect
import json
import logging
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from typing import Any, Final

from app.config import Settings

logger = logging.getLogger(__name__)

try:  # pragma: no cover - exercised through the real dependency in production
    import openai as _openai
    from openai import AsyncOpenAI as _AsyncOpenAI
except ImportError:  # pragma: no cover - graceful degradation when absent
    _openai = None
    _AsyncOpenAI = None

DEFAULT_TEMPERATURE: Final[float] = 0.7
DEFAULT_TIMEOUT_S: Final[float] = 60.0


class LLMError(RuntimeError):
    """Base error for LLM configuration and transport failures."""


class LLMConfigurationError(LLMError):
    """Raised when no usable LLM endpoint/model is configured."""


class LLMUnreachableError(LLMError):
    """Raised when the configured LLM endpoint cannot be reached."""


class LLMResponseError(LLMError):
    """Raised when the LLM returns a malformed response."""


@dataclass(slots=True)
class LLMDelta:
    """One normalized streaming event from the LLM.

    ``content`` is an assistant text fragment.  Tool-call fragments carry an
    ``index`` plus an optional id/name and an arguments fragment; the
    orchestrator accumulates fragments per index.
    """

    content: str = ""
    tool_call_id: str | None = None
    tool_name: str | None = None
    arguments_delta: str | None = None
    finish_reason: str | None = None
    index: int = 0


@dataclass(slots=True)
class LLMToolCall:
    """A complete tool call returned by a non-streaming completion."""

    id: str
    name: str
    arguments: str = "{}"

    def parsed_arguments(self) -> dict[str, Any]:
        value = json.loads(self.arguments or "{}")
        if not isinstance(value, dict):
            raise LLMResponseError("tool arguments must decode to an object")
        return value


@dataclass(slots=True)
class LLMTurnResult:
    """A complete non-streaming assistant turn."""

    text: str
    tool_calls: list[LLMToolCall] = field(default_factory=list)
    finish_reason: str | None = None


def _get(obj: Any, key: str, default: Any = None) -> Any:
    """Read a field from an SDK object or a mapping (used by tests/fakes)."""
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


class LLMClient:
    """Async OpenAI-compatible chat client."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        temperature: float = DEFAULT_TEMPERATURE,
        timeout: float = DEFAULT_TIMEOUT_S,
        *,
        client: Any = None,
    ) -> None:
        self.base_url = base_url.strip().rstrip("/")
        self._api_key = api_key.strip() or "not-needed"
        self.model = model.strip()
        self.temperature = float(temperature)
        self.timeout = float(timeout)
        if client is not None:
            self._client = client
        else:
            if not self.base_url:
                raise LLMConfigurationError("LLM base_url is not configured")
            if not self.model:
                raise LLMConfigurationError("LLM model is not configured")
            if _AsyncOpenAI is None:
                raise LLMConfigurationError(
                    "the openai package is not installed"
                )
            self._client = _AsyncOpenAI(
                base_url=self.base_url,
                api_key=self._api_key,
                timeout=self.timeout,
            )

    @classmethod
    def from_settings(cls, settings: Settings) -> LLMClient:
        """Build a client from :class:`app.config.Settings` defaults."""
        api_key = settings.default_llm_api_key.get_secret_value().strip()
        client = cls(
            base_url=settings.default_llm_base_url,
            api_key=api_key or "not-needed",
            model=settings.default_llm_model,
            temperature=getattr(settings, "llm_temperature", DEFAULT_TEMPERATURE),
            timeout=getattr(settings, "llm_timeout_s", DEFAULT_TIMEOUT_S),
        )
        return client

    @property
    def client(self) -> Any:
        return self._client

    async def stream_chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[LLMDelta]:
        """Yield normalized deltas for one streaming chat completion."""
        request: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature,
            "stream": True,
        }
        if tools:
            request["tools"] = tools

        try:
            stream = await self._client.chat.completions.create(**request)
        except Exception as exc:  # transport or SDK validation failures
            raise self._translate_error(exc) from exc

        try:
            if hasattr(stream, "__aiter__"):
                async for chunk in stream:
                    for delta in self._parse_stream_chunk(chunk):
                        yield delta
            else:
                for chunk in stream:
                    for delta in self._parse_stream_chunk(chunk):
                        yield delta
        except Exception as exc:
            raise self._translate_error(exc) from exc
        finally:
            close = getattr(stream, "close", None) or getattr(
                stream,
                "aclose",
                None,
            )
            if callable(close):
                try:
                    result = close()
                    if inspect.isawaitable(result):
                        await result
                except Exception:
                    pass

    def _parse_stream_chunk(self, chunk: Any) -> list[LLMDelta]:
        deltas: list[LLMDelta] = []
        choices = _get(chunk, "choices") or []
        for choice in choices:
            delta = _get(choice, "delta")
            content = _get(delta, "content")
            if content:
                deltas.append(LLMDelta(content=str(content)))

            tool_calls = _get(delta, "tool_calls") or []
            for tool_call in tool_calls:
                function = _get(tool_call, "function")
                raw_index = _get(tool_call, "index", 0)
                try:
                    index = int(raw_index) if raw_index is not None else 0
                except (TypeError, ValueError):
                    index = 0
                deltas.append(
                    LLMDelta(
                        index=index,
                        tool_call_id=_get(tool_call, "id"),
                        tool_name=_get(function, "name"),
                        arguments_delta=_get(function, "arguments"),
                    )
                )

            finish_reason = _get(choice, "finish_reason")
            if finish_reason:
                deltas.append(
                    LLMDelta(finish_reason=str(finish_reason))
                )
        return deltas

    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        model: str | None = None,
        max_tokens: int | None = None,
        timeout: float | None = None,
    ) -> LLMTurnResult:
        """Run one non-streaming completion (useful for probes and tests).

        ``model`` / ``max_tokens`` / ``timeout`` are optional per-request
        overrides used by the proactive vision probe.  The default path is
        unchanged for every existing caller.
        """
        request: dict[str, Any] = {
            "model": (model or self.model).strip(),
            "messages": messages,
            "temperature": self.temperature,
            "stream": False,
        }
        if max_tokens is not None:
            request["max_tokens"] = int(max_tokens)
        if timeout is not None:
            request["timeout"] = float(timeout)
        if tools:
            request["tools"] = tools
        try:
            response = await self._client.chat.completions.create(**request)
        except Exception as exc:
            raise self._translate_error(exc) from exc

        choices = _get(response, "choices") or []
        if not choices:
            raise LLMResponseError("LLM returned no choices")
        choice = choices[0]
        message = _get(choice, "message")
        text = _get(message, "content") or ""
        tool_calls: list[LLMToolCall] = []
        for tool_call in _get(message, "tool_calls") or []:
            function = _get(tool_call, "function")
            raw_arguments = _get(function, "arguments")
            tool_calls.append(
                LLMToolCall(
                    id=str(_get(tool_call, "id") or ""),
                    name=str(_get(function, "name") or ""),
                    arguments=str(raw_arguments or "{}"),
                )
            )
        finish_reason = _get(choice, "finish_reason")
        return LLMTurnResult(
            text=str(text),
            tool_calls=tool_calls,
            finish_reason=(
                str(finish_reason) if finish_reason is not None else None
            ),
        )

    async def close(self) -> None:
        """Close the underlying SDK client when it exposes an async close."""
        close = getattr(self._client, "close", None)
        if close is None:
            return
        result = close()
        if inspect.isawaitable(result):
            await result

    def _translate_error(self, exc: Exception) -> LLMError:
        if _openai is not None:
            connection_types = tuple(
                getattr(_openai, name)
                for name in ("APIConnectionError", "APITimeoutError")
                if getattr(_openai, name, None) is not None
            )
            if connection_types and isinstance(exc, connection_types):
                return LLMUnreachableError(
                    "无法连接到本地 LLM 服务，请检查 Base URL 配置。"
                )
        return LLMError(f"LLM 调用失败: {exc}")
