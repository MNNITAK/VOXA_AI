"""Conversation state for a single call.

Holds the message history the LLM sees, plus the derived transcript the
dashboard shows. The two are related but not identical: the transcript is a
human-readable record with timestamps and latency, while the history is what
gets sent to the model - windowed, with interrupted turns marked.
"""

from __future__ import annotations

import logging
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from core.config.enums import Speaker
from core.config.prompt import append_to_prompt
from core.nlp.cards import PIECES, mask, mask_dialogue
from core.nlp.numbers import mentions_numbers
from core.providers.base import Message, ToolCall, Usage

logger = logging.getLogger(__name__)

#: Rough characters-per-token. Only used to decide when to window history;
#: exact accounting comes from provider-reported usage.
_CHARS_PER_TOKEN = 4


@dataclass
class TranscriptEntry:
    """One line of the human-readable transcript."""

    speaker: Speaker
    text: str
    timestamp: float = field(default_factory=lambda: time.time())
    #: Set when a barge-in cut this turn short.
    interrupted: bool = False
    language: str | None = None
    #: Which provider produced this line (STT for user, TTS/LLM for agent).
    provider: str | None = None
    #: End-to-end latency for an agent turn, in milliseconds.
    latency_ms: float | None = None
    confidence: float | None = None
    tool_name: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "speaker": str(self.speaker),
            "text": self.text,
            "timestamp": self.timestamp,
            "interrupted": self.interrupted,
            "language": self.language,
            "provider": self.provider,
            "latency_ms": self.latency_ms,
            "confidence": self.confidence,
            "tool_name": self.tool_name,
        }


class ConversationContext:
    """Message history plus transcript for one call.

    History is windowed by an approximate token budget rather than a message
    count: a call where the caller reads out a long address should not evict
    the system prompt, and a call with fifty short exchanges should not be
    truncated prematurely.
    """

    def __init__(
        self,
        system_prompt: str,
        *,
        max_context_tokens: int = 8_000,
        keep_recent_turns: int = 6,
    ) -> None:
        self.system_prompt = system_prompt
        self.max_context_tokens = max_context_tokens
        self.keep_recent_turns = keep_recent_turns

        self._messages: list[Message] = []
        #: The last lines, as the transcript has them and, for the caller's, as the model does.
        self._said: deque[tuple[Message | None, TranscriptEntry]] = deque(maxlen=2 * PIECES)
        self._system_notes: list[str] = []
        self.transcript: list[TranscriptEntry] = []
        self.usage = Usage()
        self.started_at = time.time()
        #: Locale currently in use, updated by language detection.
        self.active_language: str | None = None

    # -- mutation ----------------------------------------------------------

    def add_user(
        self,
        text: str,
        *,
        language: str | None = None,
        provider: str | None = None,
        confidence: float | None = None,
    ) -> None:
        if not text.strip():
            return
        message = Message(role="user", content=text)
        entry = TranscriptEntry(
            speaker=Speaker.USER,
            text=text,
            language=language,
            provider=provider,
            confidence=confidence,
        )
        self._messages.append(message)
        self.transcript.append(entry)
        # Neither the model nor any record sees a card number or an OTP, also if it came in pieces.
        self._said.append((message, entry))
        if not mentions_numbers(text):
            return
        masked = mask_dialogue([(str(e.speaker), e.text) for _, e in self._said])
        for (earlier, line), clean in zip(self._said, masked, strict=True):
            line.text = clean
            if earlier is not None:
                earlier.content = clean

    def add_agent(
        self,
        text: str,
        *,
        interrupted: bool = False,
        tool_calls: list[ToolCall] | None = None,
        provider: str | None = None,
        latency_ms: float | None = None,
    ) -> None:
        if not text.strip() and not tool_calls and not interrupted:
            return

        content = text
        if interrupted:
            # Tell the model the caller only heard part of this. Without the
            # marker it assumes the whole turn landed and will reference
            # information the caller never actually received.
            content = (
                f"{text} [interrupted by caller mid-sentence]"
                if text.strip()
                else "[interrupted by caller before any audio was heard]"
            )

        self._messages.append(
            Message(
                role="assistant",
                content=content,
                tool_calls=tool_calls or [],
                interrupted=interrupted,
            )
        )
        if text.strip():
            self.transcript.append(
                TranscriptEntry(
                    speaker=Speaker.AGENT,
                    text=mask(text),
                    interrupted=interrupted,
                    provider=provider,
                    latency_ms=latency_ms,
                )
            )
            self._said.append((None, self.transcript[-1]))

    def add_tool_result(self, tool_call_id: str, name: str, result: str) -> None:
        self._messages.append(
            Message(role="tool", content=result, tool_call_id=tool_call_id)
        )
        self.transcript.append(
            TranscriptEntry(speaker=Speaker.TOOL, text=mask(result), tool_name=name)
        )

    def add_system_note(self, text: str) -> None:
        """Add trusted context mid-call (e.g. personal facts after PIN verification).

        Notes go into the system message, not the history: they are never
        windowed out, never appear in the transcript, and a caller cannot forge
        one by saying "[system] ...".
        """
        if text.strip():
            self._system_notes.append(text.strip())

    def record_usage(self, usage: Usage) -> None:
        self.usage = self.usage + usage

    # -- reads -------------------------------------------------------------

    def messages_for_llm(self, *, extra_system: str | None = None) -> list[Message]:
        """The full prompt: system message followed by windowed history."""
        system = self.system_prompt
        if self._system_notes or extra_system:
            notes = "\n\n".join(self._system_notes)
            system = append_to_prompt(
                system, f"# Added during the call\n{notes}" if notes else None, extra_system
            )
        return [Message(role="system", content=system), *self._window()]

    def _window(self) -> list[Message]:
        """Trim history to fit the token budget, keeping recent turns intact.

        Trimming from the front preserves recency, which is what matters in a
        phone conversation. The cut point is snapped so a tool result is never
        separated from the assistant turn that requested it - an orphaned tool
        message is a hard API error on every provider.
        """
        budget_chars = self.max_context_tokens * _CHARS_PER_TOKEN
        total = sum(len(m.content) for m in self._messages)
        if total <= budget_chars:
            return list(self._messages)

        kept: list[Message] = []
        running = 0
        for message in reversed(self._messages):
            size = len(message.content)
            if running + size > budget_chars and len(kept) >= self.keep_recent_turns:
                break
            kept.append(message)
            running += size

        kept.reverse()

        # Drop leading tool results whose originating assistant turn was cut.
        while kept and kept[0].role == "tool":
            kept.pop(0)

        if len(kept) < len(self._messages):
            logger.debug("context windowed: %d -> %d messages", len(self._messages), len(kept))
        return kept

    @property
    def turn_count(self) -> int:
        return sum(1 for m in self._messages if m.role == "user")

    @property
    def duration_s(self) -> float:
        return time.time() - self.started_at

    @property
    def last_agent_text(self) -> str:
        for entry in reversed(self.transcript):
            if entry.speaker == Speaker.AGENT:
                return entry.text
        return ""

    def truncate_last_agent_turn(self, spoken_text: str) -> None:
        """Rewrite the last agent turn to what the caller actually heard.

        Called after a barge-in: the generated text and the delivered audio
        diverge at the interruption point, and history must reflect the latter.
        """
        for message in reversed(self._messages):
            if message.role == "assistant":
                message.content = (
                    f"{spoken_text} [interrupted by caller mid-sentence]"
                    if spoken_text.strip()
                    else "[interrupted by caller before speaking]"
                )
                message.interrupted = True
                break

        for entry in reversed(self.transcript):
            if entry.speaker == Speaker.AGENT:
                entry.text = spoken_text
                entry.interrupted = True
                break

    def transcript_text(self) -> str:
        """Flat transcript, for summarisation and the call-history view."""
        lines = []
        for entry in self.transcript:
            if entry.speaker == Speaker.TOOL:
                continue
            label = "Agent" if entry.speaker == Speaker.AGENT else "Caller"
            suffix = " [interrupted]" if entry.interrupted else ""
            lines.append(f"{label}: {entry.text}{suffix}")
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        return {
            "turns": self.turn_count,
            "duration_s": round(self.duration_s, 2),
            "active_language": self.active_language,
            "usage": {
                "prompt_tokens": self.usage.prompt_tokens,
                "completion_tokens": self.usage.completion_tokens,
                "characters": self.usage.characters,
                "audio_seconds": round(self.usage.audio_seconds, 2),
            },
            "transcript": [e.to_dict() for e in self.transcript],
        }
