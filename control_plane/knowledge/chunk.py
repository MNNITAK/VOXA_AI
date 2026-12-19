"""Cutting a document into passages that fit a prompt (§11.2 B1). Text is never reworded."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass

from control_plane.knowledge.extract import Block

#: Three of these and their headings fit one tool answer.
MAX_PASSAGE = 1_000

_SENTENCE = re.compile(r"(?<=[.!?।])\s+")


@dataclass(frozen=True)
class Piece:
    text: str
    heading: str | None = None


def split(blocks: list[Block]) -> list[Piece]:
    """Neighbours under one heading share a passage. A long table repeats its first row."""
    pieces: list[Piece] = []
    text, heading = "", None
    for block in blocks:
        for part in _parts(block):
            joined = f"{text}\n{part}" if text else part
            if text and (block.heading != heading or len(joined) > MAX_PASSAGE):
                pieces.append(Piece(text, heading))
                joined = part
            text, heading = joined, block.heading
    if text:
        pieces.append(Piece(text, heading))
    return pieces


def _parts(block: Block) -> Iterator[str]:
    if len(block.text) <= MAX_PASSAGE:
        yield block.text
        return
    lines = block.text.split("\n")
    # The names of the columns: without them "45,000" could be any fee.
    header = lines[0] if block.table and len(lines[0]) <= MAX_PASSAGE // 4 else ""
    units = lines[1:] if header else lines if len(lines) > 1 else _SENTENCE.split(block.text)
    text = header
    for unit in (piece for unit in units for piece in _short(unit, MAX_PASSAGE - len(header) - 1)):
        if text and text != header and len(text) + 1 + len(unit) > MAX_PASSAGE:
            yield text
            text = header
        text = f"{text}\n{unit}" if text else unit
    if text:
        yield text


def _short(text: str, limit: int) -> Iterator[str]:
    """Sentences, or failing that words, no longer than ``limit``."""
    while len(text) > limit:
        cut = max((m.start() for m in _SENTENCE.finditer(text[:limit])), default=0)
        cut = cut or text.rfind(" ", 1, limit)
        cut = cut if cut > 0 else limit
        yield text[:cut].strip()
        text = text[cut:].strip()
    if text:
        yield text
