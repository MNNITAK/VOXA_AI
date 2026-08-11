"""Text processing between the LLM and TTS.

Two jobs, both about perceived latency and naturalness:

**Sentence chunking.** The LLM streams tokens; TTS needs text. Waiting for the
whole response before synthesising adds its full generation time to the pause
before the agent speaks. Instead we emit each sentence the moment it is
complete, so synthesis of sentence one overlaps generation of sentence two. The
first chunk is deliberately allowed to be shorter - time-to-first-audio is what
the caller perceives as responsiveness.

**Speech normalisation.** Models emit markdown, digit strings and symbols that
TTS reads literally ("asterisk asterisk", "dollar two five"). The prompt asks
them not to, but prompts are not guarantees, so we clean up here as well.
"""

from __future__ import annotations

import re

#: Sentence-final punctuation across Latin, CJK, Arabic and Devanagari scripts.
_TERMINAL = ".!?。！？…۔؟।॥"
#: Punctuation that marks a natural pause - usable as a chunk boundary when a
#: sentence is running long.
_CLAUSE = ",;:、，；：—"

#: Abbreviations whose trailing period is not a sentence end.
_ABBREVIATIONS = frozenset(
    {
        "mr", "mrs", "ms", "dr", "prof", "sr", "jr", "st", "mt",
        "inc", "ltd", "co", "corp", "vs", "etc", "eg", "ie", "approx",
        "jan", "feb", "mar", "apr", "jun", "jul", "aug", "sep", "sept", "oct", "nov", "dec",
        "a.m", "p.m", "u.s", "u.k",
    }
)

_MARKDOWN_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"```[\s\S]*?```"), " "),          # fenced code blocks
    (re.compile(r"`([^`]*)`"), r"\1"),              # inline code
    (re.compile(r"\*\*([^*]+)\*\*"), r"\1"),        # bold
    (re.compile(r"(?<!\w)\*([^*\n]+)\*(?!\w)"), r"\1"),  # italic
    (re.compile(r"(?<!\w)_([^_\n]+)_(?!\w)"), r"\1"),    # underscore italic
    (re.compile(r"^#{1,6}\s*", re.MULTILINE), ""),  # headings
    (re.compile(r"^\s*[-*+]\s+", re.MULTILINE), ""),  # bullets
    (re.compile(r"^\s*\d+\.\s+", re.MULTILINE), ""),  # numbered lists
    (re.compile(r"\[([^\]]+)\]\([^)]+\)"), r"\1"),  # links -> label only
    (re.compile(r"^\s*>\s?", re.MULTILINE), ""),    # blockquotes
    (re.compile(r"^\s*[-*_]{3,}\s*$", re.MULTILINE), ""),  # horizontal rules
)

#: Emoji and pictographs, which most TTS engines either skip or mangle.
_EMOJI = re.compile(
    "[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF←-⇿⬀-⯿]+"
)

_WHITESPACE = re.compile(r"\s+")


def strip_markup(text: str) -> str:
    """Remove markdown and emoji so TTS does not read them aloud."""
    if not text:
        return ""
    for pattern, replacement in _MARKDOWN_PATTERNS:
        text = pattern.sub(replacement, text)
    text = _EMOJI.sub(" ", text)
    return _WHITESPACE.sub(" ", text).strip()


def _ends_sentence(text: str) -> bool:
    """True when ``text`` ends at a real sentence boundary.

    Guards against splitting on abbreviations ("Dr.") and decimals ("3.5"),
    both of which would otherwise produce an unnatural mid-phrase pause.
    """
    stripped = text.rstrip()
    if not stripped or stripped[-1] not in _TERMINAL:
        return False

    if stripped[-1] == ".":
        # Decimal number: "...3.5" - the char before the dot and the one after
        # would both be digits, so check the token instead.
        token = stripped[:-1].split()[-1].lower() if stripped[:-1].split() else ""
        if token in _ABBREVIATIONS:
            return False
        # Single initial, e.g. "J." in a name.
        if len(token) == 1 and token.isalpha():
            return False
        if token and token[-1].isdigit():
            return False
    return True


class SentenceChunker:
    """Accumulates streamed tokens and yields speakable chunks.

    ``first_chunk_min_chars`` is lower than ``min_chars`` on purpose: getting
    *something* to TTS quickly matters far more for perceived responsiveness
    than the first chunk being a full sentence.
    """

    def __init__(
        self,
        *,
        min_chars: int = 40,
        first_chunk_min_chars: int = 12,
        max_chars: int = 250,
    ) -> None:
        self.min_chars = min_chars
        self.first_chunk_min_chars = first_chunk_min_chars
        self.max_chars = max_chars
        self._buffer = ""
        self._emitted = 0

    @property
    def _threshold(self) -> int:
        return self.first_chunk_min_chars if self._emitted == 0 else self.min_chars

    def push(self, token: str) -> list[str]:
        """Add streamed text; return any chunks now ready to synthesise."""
        if not token:
            return []
        self._buffer += token

        chunks: list[str] = []
        while True:
            chunk = self._extract()
            if chunk is None:
                break
            chunks.append(chunk)
        return chunks

    def _extract(self) -> str | None:
        buffer = self._buffer
        if len(buffer.strip()) < self._threshold:
            return None

        # Preferred boundary: a real sentence end.
        for i in range(len(buffer) - 1, -1, -1):
            if buffer[i] in _TERMINAL and _ends_sentence(buffer[: i + 1]):
                candidate = buffer[: i + 1]
                if len(candidate.strip()) >= self._threshold:
                    self._buffer = buffer[i + 1 :]
                    self._emitted += 1
                    return candidate.strip()
                break

        # The model is producing a long run-on; break at a clause boundary
        # rather than letting time-to-audio grow without bound.
        if len(buffer) >= self.max_chars:
            for i in range(len(buffer) - 1, self._threshold - 1, -1):
                if buffer[i] in _CLAUSE:
                    self._buffer = buffer[i + 1 :]
                    self._emitted += 1
                    return buffer[: i + 1].strip()
            # No clause boundary either - split on the last word break.
            split = buffer.rfind(" ", 0, self.max_chars)
            if split > self._threshold:
                self._buffer = buffer[split:]
                self._emitted += 1
                return buffer[:split].strip()

        return None

    def flush(self) -> str:
        """Return whatever remains at end of generation."""
        remainder = self._buffer.strip()
        self._buffer = ""
        if remainder:
            self._emitted += 1
        return remainder

    def reset(self) -> None:
        self._buffer = ""
        self._emitted = 0

    @property
    def pending(self) -> str:
        return self._buffer


def truncate_at_played(text: str, played_fraction: float) -> str:
    """Estimate how much of an interrupted utterance the caller actually heard.

    Used when barge-in cuts the agent off: the conversation history should
    record what was *heard*, not what was generated, or the model will assume
    the caller received information they never did.

    Word-count proportional is an approximation - real speech rate varies - but
    it is far better than recording the full text, and it degrades gracefully.
    """
    if played_fraction >= 0.99:
        return text
    if played_fraction <= 0.0 or not text:
        return ""

    words = text.split()
    spoken = max(1, int(len(words) * played_fraction))
    return " ".join(words[:spoken])
