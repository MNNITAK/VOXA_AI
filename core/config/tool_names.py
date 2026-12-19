"""LLM-safe tool names.

Connector tools have dotted names (``calendar.create_event``) and operators may
name a webhook anything, but OpenAI-style APIs only accept
``[a-zA-Z0-9_-]{1,64}`` (Gemini also wants a letter or underscore first). A
:class:`ToolNameMap` gives each tool of an agent a name every provider accepts
and maps it back.

The result depends only on the *set* of names, never on their order, so the
prompt and the tool registry can each build the map and agree.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from collections.abc import Iterable

MAX_LENGTH = 64

_SAFE = re.compile(r"[a-zA-Z_][a-zA-Z0-9_-]{0,63}")
_UNSAFE_CHARS = re.compile(r"[^a-zA-Z0-9_-]")


def is_llm_safe(name: str) -> bool:
    return _SAFE.fullmatch(name) is not None


def _sanitise(name: str) -> str:
    safe = _UNSAFE_CHARS.sub("_", name)
    if not re.match(r"[a-zA-Z_]", safe):
        safe = f"t_{safe}"
    return safe[:MAX_LENGTH]


class ToolNameMap:
    """A bijection between the tool names of one agent and their LLM-safe names.

    Names that are already safe are unchanged. Others are sanitised
    (``calendar.create_event`` → ``calendar_create_event``); when that would
    collide with another tool, a digest of the original name is appended.
    """

    def __init__(self, names: Iterable[str]) -> None:
        originals = set(names)
        self._to_llm = {name: name for name in originals if is_llm_safe(name)}
        unsafe = {name: _sanitise(name) for name in originals - self._to_llm.keys()}
        wanted = Counter(unsafe.values())
        taken = set(self._to_llm)

        clashing: list[str] = []
        for name, safe in unsafe.items():
            if safe in taken or wanted[safe] > 1:
                clashing.append(name)
            else:
                self._to_llm[name] = safe
        taken.update(self._to_llm.values())

        for name in sorted(clashing):
            digest = hashlib.sha256(name.encode()).hexdigest()
            length = 8
            while (safe := f"{unsafe[name][: MAX_LENGTH - length - 1]}_{digest[:length]}") in taken:
                length += 1
            self._to_llm[name] = safe
            taken.add(safe)

        self._to_original = {safe: name for name, safe in self._to_llm.items()}

    def to_llm(self, name: str) -> str:
        """The name to advertise for ``name``. Raises ``KeyError`` for an unknown tool."""
        return self._to_llm[name]

    def to_original(self, llm_name: str) -> str | None:
        """The tool the model means, or ``None`` if it named one that does not exist.

        Models sometimes echo the original spelling; that is accepted, and is
        unambiguous because an unsafe name is never an LLM name.
        """
        if llm_name in self._to_original:
            return self._to_original[llm_name]
        return llm_name if llm_name in self._to_llm else None
