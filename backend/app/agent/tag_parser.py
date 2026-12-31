"""Streaming avatar-tag parsing and TTS text sanitisation.

LLM replies begin with optional sentence-level control tags:

    [mood:happy][action:bow]主人，欢迎回来！

Only ``normal|happy|thinking|worried|pout|sleepy`` and
``none|bow|wave|note|remind|sit`` are valid; unknown values degrade to
``normal``/``none``.  :class:`StreamTagBuffer` buffers the opening tag prefix
so a chunk split at ``[mood:hap`` never leaks a partial tag into ``chat.delta``.

``sanitize_for_tts`` always removes control tags, Markdown symbols and URLs.
Inline Chinese vocal events such as ``[笑]`` and ``[叹气]`` are preserved only
for the ``jingjing_breeze`` provider (Breeze TTS 2); other engines strip them.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Final, Literal, cast

MoodType = Literal["normal", "happy", "thinking", "worried", "pout", "sleepy"]
ActionType = Literal["none", "bow", "wave", "note", "remind", "sit"]

MOOD_VALUES: Final[tuple[str, ...]] = (
    "normal",
    "happy",
    "thinking",
    "worried",
    "pout",
    "sleepy",
)
ACTION_VALUES: Final[tuple[str, ...]] = (
    "none",
    "bow",
    "wave",
    "note",
    "remind",
    "sit",
)
ALLOWED_MOODS: Final[frozenset[str]] = frozenset(MOOD_VALUES)
ALLOWED_ACTIONS: Final[frozenset[str]] = frozenset(ACTION_VALUES)
VALID_MOODS: Final[frozenset[str]] = ALLOWED_MOODS
VALID_ACTIONS: Final[frozenset[str]] = ALLOWED_ACTIONS

TAG_PATTERN = re.compile(
    r"^\s*(?:\[mood:\s*([^\]]*)\])?\s*"
    r"(?:\[action:\s*([^\]]*)\])?\s*",
    re.IGNORECASE,
)

_CONTROL_TAG_RE = re.compile(r"\[(?:mood|action):\s*[^\]]*\]?", re.IGNORECASE)
_INLINE_EVENT_RE = re.compile(r"\[(?:笑|叹气)\]")
_MARKDOWN_LINK_RE = re.compile(
    r"!\[([^\]]*)\]\([^)]*\)|\[([^\]]+)\]\([^)]*\)"
)
_URL_RE = re.compile(
    r"(?:https?://|ftp://|www\.)[^\s<>()]+",
    re.IGNORECASE,
)
_MARKDOWN_CHAR_RE = re.compile(r"[*#`]")
_WHITESPACE_RE = re.compile(r"\s+")

_NEED_MORE = object()
_CONTINUE = object()

MOOD_SYNONYMS: Final[dict[str, str]] = {
    "困": "sleepy",
    "困倦": "sleepy",
    "犯困": "sleepy",
    "累": "sleepy",
    "开心": "happy",
    "高兴": "happy",
    "愉快": "happy",
    "兴奋": "happy",
    "鼓腮": "pout",
    "生气": "pout",
    "傲娇": "pout",
    "不满": "pout",
    "气": "pout",
    "思考": "thinking",
    "思索": "thinking",
    "疑惑": "thinking",
    "担心": "worried",
    "担忧": "worried",
    "关切": "worried",
    "难过": "worried",
    "正常": "normal",
    "平静": "normal",
    "普通": "normal",
    "自然": "normal",
}
ACTION_SYNONYMS: Final[dict[str, str]] = {
    "待机": "none",
    "无": "none",
    "站立": "none",
    "静止": "none",
    "挥手": "wave",
    "招手": "wave",
    "打招呼": "wave",
    "鞠躬": "bow",
    "行礼": "bow",
    "记录": "note",
    "记笔记": "note",
    "写字": "note",
    "提醒": "remind",
    "警告": "remind",
    "坐下": "sit",
    "坐": "sit",
}


@dataclass(frozen=True, slots=True)
class TagState:
    """Resolved avatar state carried by the opening tags."""

    mood: MoodType = "normal"
    action: ActionType = "none"

    def as_payload(self) -> dict[str, str]:
        return {"mood": self.mood, "action": self.action}


@dataclass(frozen=True, slots=True)
class TagParseResult:
    """Result of parsing a complete (non-streaming) reply header."""

    mood: MoodType
    action: ActionType
    clean_text: str
    raw_tags: str = ""

    def state(self) -> TagState:
        return TagState(self.mood, self.action)


def _normalise_mood(raw: str | None) -> MoodType:
    if raw is None:
        return "normal"
    value = raw.strip().lower()
    if value in ALLOWED_MOODS:
        return cast(MoodType, value)
    mapped = MOOD_SYNONYMS.get(value)
    if mapped in ALLOWED_MOODS:
        return cast(MoodType, mapped)
    return "normal"


def _normalise_action(raw: str | None) -> ActionType:
    if raw is None:
        return "none"
    value = raw.strip().lower()
    if value in ALLOWED_ACTIONS:
        return cast(ActionType, value)
    mapped = ACTION_SYNONYMS.get(value)
    if mapped in ALLOWED_ACTIONS:
        return cast(ActionType, mapped)
    return "none"


def parse_tags(text: str) -> TagParseResult:
    """Parse sentence-initial ``[mood:...]``/``[action:...]`` tags."""
    value = text or ""
    match = TAG_PATTERN.match(value)
    if match is None:
        return TagParseResult("normal", "none", value, "")
    return TagParseResult(
        mood=_normalise_mood(match.group(1)),
        action=_normalise_action(match.group(2)),
        clean_text=value[match.end() :],
        raw_tags=value[: match.end()],
    )


def _scan_tag(text: str, prefix: str) -> tuple[str, str] | object:
    """Scan a tag whose opener already matched ``prefix``.

    Returns ``(value, remainder)`` or ``_NEED_MORE`` if the closing bracket
    has not arrived.  Any character except ``]`` (Chinese, spaces, emoji, …)
    is accepted so an invalid value is still stripped and downgraded.
    """
    index = len(prefix)
    start = index
    while index < len(text):
        char = text[index]
        if char == "]":
            return text[start:index], text[index + 1 :]
        index += 1
    return _NEED_MORE


class StreamTagBuffer:
    """Incrementally consume LLM chunks and emit tag-free body text.

    ``feed`` returns the body delta that is safe to send as ``chat.delta``.
    The ``on_state`` callback fires exactly once, before any body text from the
    corresponding chunk is returned.  Call :meth:`flush` at end-of-stream to
    resolve a reply that never produced body text or ended in a partial tag.
    """

    _START = 0
    _AFTER_MOOD = 1
    _TAGS_DONE = 2
    _BODY = 3

    def __init__(
        self,
        on_state: Callable[[TagState], Any] | None = None,
    ) -> None:
        self._on_state = on_state
        self._pending = ""
        self._stage = self._START
        self._mood: MoodType = "normal"
        self._action: ActionType = "none"
        self._state_emitted = False
        self._closed = False
        self._clean_parts: list[str] = []

    @property
    def state(self) -> TagState:
        return TagState(self._mood, self._action)

    @property
    def state_resolved(self) -> bool:
        return self._state_emitted

    @property
    def clean_text(self) -> str:
        """All body text emitted so far, with control tags removed."""
        return "".join(self._clean_parts)

    def feed(self, chunk: str) -> str:
        """Consume a chunk and return the tag-free body delta."""
        if self._closed:
            raise RuntimeError("StreamTagBuffer.feed() called after flush()")
        if not chunk:
            return ""
        if not isinstance(chunk, str):
            raise TypeError("chunk must be a string")
        if self._stage == self._BODY:
            return self._emit_text(chunk)
        self._pending += chunk
        return self._process(final=False)

    def flush(self) -> str:
        """Finalize the stream and return any remaining body text."""
        if self._closed:
            return ""
        self._closed = True
        if self._stage == self._BODY:
            pending, self._pending = self._pending, ""
            return self._emit_text(pending)
        return self._process(final=True)

    def reset(self) -> None:
        """Reset the buffer so it can parse another reply."""
        self._pending = ""
        self._stage = self._START
        self._mood = "normal"
        self._action = "none"
        self._state_emitted = False
        self._closed = False
        self._clean_parts.clear()

    def _emit_state(self) -> None:
        if self._state_emitted:
            return
        self._state_emitted = True
        if self._on_state is not None:
            self._on_state(self.state)

    def _emit_text(self, text: str) -> str:
        if not text:
            return ""
        self._clean_parts.append(text)
        return text

    def _resolve_body(self, text: str) -> str:
        self._emit_state()
        self._stage = self._BODY
        self._pending = ""
        return text

    def _process(self, *, final: bool) -> str:
        emitted: list[str] = []
        while True:
            if self._stage == self._BODY:
                pending, self._pending = self._pending, ""
                if pending:
                    emitted.append(pending)
                break

            # TAG_PATTERN consumes leading/inter-tag/trailing whitespace.
            self._pending = self._pending.lstrip()
            if not self._pending:
                if final:
                    self._emit_state()
                break

            if self._stage == self._START:
                outcome = self._parse_start(final)
            elif self._stage == self._AFTER_MOOD:
                outcome = self._parse_after_mood(final)
            else:
                outcome = self._parse_tags_done()

            if outcome is _NEED_MORE:
                break
            if outcome is _CONTINUE:
                continue
            emitted.append(cast(str, outcome))
            break

        text = "".join(emitted)
        return self._emit_text(text) if text else ""

    def _parse_start(self, final: bool) -> object:
        text = self._pending
        lower = text.lower()

        if lower.startswith("[mood:"):
            parsed = _scan_tag(text, "[mood:")
            if parsed is _NEED_MORE:
                if final:
                    self._pending = ""
                    self._emit_state()
                    return ""
                return _NEED_MORE
            value, rest = parsed
            self._mood = _normalise_mood(value)
            self._pending = rest
            self._stage = self._AFTER_MOOD
            return _CONTINUE

        if lower.startswith("[action:"):
            parsed = _scan_tag(text, "[action:")
            if parsed is _NEED_MORE:
                if final:
                    self._pending = ""
                    self._emit_state()
                    return ""
                return _NEED_MORE
            value, rest = parsed
            self._action = _normalise_action(value)
            self._pending = rest
            self._stage = self._TAGS_DONE
            return _CONTINUE

        if "[mood:".startswith(lower) or "[action:".startswith(lower):
            if final:
                self._pending = ""
                self._emit_state()
                return ""
            return _NEED_MORE

        return self._resolve_body(text)

    def _parse_after_mood(self, final: bool) -> object:
        text = self._pending
        lower = text.lower()

        if lower.startswith("[action:"):
            parsed = _scan_tag(text, "[action:")
            if parsed is _NEED_MORE:
                if final:
                    self._pending = ""
                    self._emit_state()
                    return ""
                return _NEED_MORE
            value, rest = parsed
            self._action = _normalise_action(value)
            self._pending = rest
            self._stage = self._TAGS_DONE
            return _CONTINUE

        if "[action:".startswith(lower):
            if final:
                self._pending = ""
                self._emit_state()
                return ""
            return _NEED_MORE

        return self._resolve_body(text)

    def _parse_tags_done(self) -> str:
        return self._resolve_body(self._pending)


def _replace_markdown_link(match: re.Match[str]) -> str:
    if match.group(1) is not None:
        # Image syntax: drop the whole image reference.
        return ""
    return match.group(2) or ""


def sanitize_for_tts(text: str, provider: str) -> str:
    """Remove control tags/Markdown/URLs and prepare text for speech.

    ``jingjing_breeze`` keeps Chinese inline vocal events ``[笑]`` and
    ``[叹气]``; every other provider strips them as unsupported syntax.
    """
    value = text or ""
    provider_name = (
        provider.strip().lower() if isinstance(provider, str) else ""
    )
    preserve_inline_events = provider_name == "jingjing_breeze"

    cleaned = _CONTROL_TAG_RE.sub("", value)
    cleaned = _MARKDOWN_LINK_RE.sub(_replace_markdown_link, cleaned)
    cleaned = _URL_RE.sub("", cleaned)
    cleaned = _MARKDOWN_CHAR_RE.sub("", cleaned)
    if not preserve_inline_events:
        cleaned = _INLINE_EVENT_RE.sub("", cleaned)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    return cleaned
