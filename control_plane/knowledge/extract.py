"""A document as headings and text (§11.2 B1).

The parsers meet files from strangers, so :func:`extract` runs them in a process
of its own: no secrets in its environment, a limit on time, memory and what
comes back, and a crash or an endless loop costs one document instead of the scheduler, which also
places the calls. This module is that process too (``python -m
control_plane.knowledge.extract``) and must import nothing of the application.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import re
import sys
import unicodedata
import zipfile
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

MAX_PAGES = 200
#: About 400 printed pages.
MAX_CHARS = 1_000_000
#: The scheduler stores these one by one; a long brochure has a few hundred.
MAX_PASSAGES = 5_000
#: Paragraphs while reading, before small ones are joined: keeps the memory down.
MAX_BLOCKS = 50_000
#: A Word file is a zip: what its text may grow to.
MAX_XML_BYTES = 50 * 1024 * 1024
TIMEOUT_S = 90.0
CPU_S = 60
MEMORY_BYTES = 384 * 1024 * 1024

PDF, DOCX, HTML, TEXT = "pdf", "docx", "html", "text"


class Unreadable(Exception):
    """There is nothing to read in it. The message is for the owner, and trying again will not help."""


_TOO_LONG = "The document is too long. Split it, or upload only the part callers ask about."
_TOO_MANY = "The document has too many separate sections. Upload only the part callers ask about, with fewer headings."


@dataclass(slots=True)
class Block:
    """A paragraph or a table (rows on lines, cells split by `` | ``)."""

    text: str
    heading: str | None = None
    table: bool = False


@dataclass
class Document:
    blocks: list[Block] = field(default_factory=list)
    title: str | None = None

    def add(self, text: str, heading: str | None = None, table: bool = False) -> None:
        if len(self.blocks) >= MAX_BLOCKS:
            raise Unreadable(_TOO_MANY)
        self.blocks.append(Block(text, heading, table))


@dataclass(frozen=True)
class Piece:
    """A passage: what a search finds."""

    text: str
    heading: str | None = None


@dataclass
class Reading:
    pieces: list[Piece]
    title: str | None = None


def sniff(data: bytes, content_type: str = "", filename: str = "") -> str:
    """What a file is, by its first bytes rather than its name."""
    if not data.strip():
        raise Unreadable("The file is empty.")
    if b"%PDF-" in data[:1024]:
        return PDF
    if data.startswith(b"PK\x03\x04"):
        with contextlib.suppress(zipfile.BadZipFile), zipfile.ZipFile(io.BytesIO(data)) as archive:
            if "word/document.xml" in archive.namelist():
                return DOCX
    elif not data.startswith(b"\xd0\xcf\x11\xe0") and (b"\x00" not in data[:4096] or _bom(data)):
        looks = data[:2048].lower()
        is_html = "html" in content_type.lower() or filename.lower().endswith((".html", ".htm"))
        return HTML if is_html or b"<!doctype html" in looks or b"<html" in looks else TEXT
    raise Unreadable("This kind of file cannot be read. Use PDF, Word (.docx), text or Markdown.")


async def extract(data: bytes, kind: str) -> Reading:
    """Read ``data`` and cut it into passages in another process. Raises :class:`Unreadable`."""
    root = str(Path(__file__).resolve().parents[2])
    env = {"PYTHONPATH": os.pathsep.join([root, *filter(None, [os.environ.get("PYTHONPATH")])])}
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "control_plane.knowledge.extract", kind,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        env=env, cwd=root,
    )
    try:
        async with asyncio.timeout(TIMEOUT_S):
            out, _ = await process.communicate(data)
    except TimeoutError:
        raise Unreadable("The document took too long to read. Try a smaller one.") from None
    finally:
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()
    try:
        answer = json.loads(out)
    except ValueError:  # it crashed or ran out of memory
        raise Unreadable("The document could not be read. It may be damaged.") from None
    if "error" in answer:
        raise Unreadable(answer["error"])
    return Reading([Piece(*p) for p in answer["pieces"]], answer["title"])


# --------------------------------------------------------------------------- #
#  The parsers
# --------------------------------------------------------------------------- #


def parse(data: bytes, kind: str) -> Document:
    document = {PDF: _pdf, DOCX: _docx, HTML: _html, TEXT: lambda d: _plain(_decode(d))}[kind](data)
    blocks, size, before = [], 0, None
    for block in document.blocks:
        block.text, block.heading = _clean(block.text), _clean((block.heading or "")[:1_000])[:255] or None
        if not block.text:
            continue
        blocks.append(block)
        size += len(block.text) + (len(block.heading or "") if block.heading != before else 0)
        before = block.heading
        if size > MAX_CHARS:
            raise Unreadable(_TOO_LONG)
    if not any(ch.isalnum() for block in blocks for ch in block.text):
        raise Unreadable(
            "No text was found. It looks like a scan or a picture: upload a version with real text."
            if kind == PDF
            else "No text was found."
        )
    return Document(blocks, _clean(document.title or "")[:255] or None)


def _clean(text: str) -> str:
    """The same words and digits; only spacing and invisible characters change."""
    text = unicodedata.normalize("NFC", text).replace("\u00a0", " ").replace("\r", "\n")
    for ligature, letters in (("\ufb00", "ff"), ("\ufb01", "fi"), ("\ufb02", "fl"), ("\ufb03", "ffi"), ("\ufb04", "ffl")):
        text = text.replace(ligature, letters)
    # Joiners (U+200C, U+200D) belong to Indian scripts. NUL cannot be stored.
    text = "".join(
        ch for ch in text
        if ch in "\n\t\u200c\u200d" or unicodedata.category(ch) not in ("Cc", "Cf", "Cs", "Co")
    )
    lines = (re.sub(r"[ \t]+", " ", line).strip() for line in text.split("\n"))
    return "\n".join(line for line in lines if line)


def _bom(data: bytes) -> str | None:
    if data.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig"
    return "utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else None


def _decode(data: bytes, declared: str | None = None) -> str:
    for encoding in (_bom(data), "utf-8", declared):
        with contextlib.suppress(LookupError, UnicodeDecodeError):
            if encoding:
                return data.decode(encoding)
    return data.decode("cp1252", errors="replace")


_MARKDOWN = re.compile(r"#{1,6}\s+(.+?)\s*#*$")
_TABLE_RULE = re.compile(r"\|?[\s:|-]*-{3}[\s:|-]*")


def _heading(line: str) -> str | None:
    """Markdown headings, and lines in capitals, as brochures have them."""
    if found := _MARKDOWN.match(line):
        return found.group(1).strip("*_ ")
    letters = [ch for ch in line if ch.isalpha()]
    capitals = len(letters) >= 4 and all(ch.isupper() for ch in letters)
    return line.rstrip(":") if capitals and len(line) <= 80 and not re.search(r"\d{3}|\|", line) else None


def _plain(text: str, heading: str | None = None) -> Document:
    document = Document()
    lines: list[str] = []
    table = False

    def flush() -> None:
        if lines:
            document.add("\n".join(lines), heading, table)
            lines.clear()

    for raw in text.replace("\r\n", "\n").split("\n"):
        line = raw.strip()
        found = _heading(line) if line else None
        if found or not line:
            flush()
            heading = found or heading
            continue
        if _TABLE_RULE.fullmatch(line) and "|" in line:
            continue
        is_row = "|" in line
        if is_row != table:
            flush()
            table = is_row
        lines.append(line.strip("|").strip() if is_row else line)
    flush()
    return document


def _pdf(data: bytes) -> Document:
    from pypdf import PdfReader
    from pypdf.errors import PyPdfError

    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted and not reader.decrypt(""):
            raise Unreadable("The PDF is locked with a password. Upload one without it.")
        count = len(reader.pages)
        if count > MAX_PAGES:
            raise Unreadable(f"The PDF has {count} pages; the limit is {MAX_PAGES}. Split it.")
        document = Document()
        heading = None
        for page in reader.pages:
            page_blocks = _plain(_page_text(page), heading).blocks
            heading = page_blocks[-1].heading if page_blocks else heading
            document.blocks += page_blocks
            if len(document.blocks) > MAX_BLOCKS:
                raise Unreadable(_TOO_MANY)
        with contextlib.suppress(Exception):
            document.title = reader.metadata.title if reader.metadata else None
        return document
    except (PyPdfError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as exc:
        raise Unreadable("The PDF could not be read. It may be damaged.") from exc


def _page_text(page: Any) -> str:
    """With its layout, which keeps a row of a fee table on one line."""
    with contextlib.suppress(Exception):
        text = page.extract_text(extraction_mode="layout")
        if text.strip():
            return "\n".join(re.sub(r"(?<=\S) {3,}(?=\S)", " | ", line) for line in text.split("\n"))
    return page.extract_text() or ""


_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _docx(data: bytes) -> Document:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if archive.getinfo("word/document.xml").file_size > MAX_XML_BYTES:
                raise Unreadable("The document is too long.")
            with archive.open("word/document.xml") as part:
                xml = part.read(MAX_XML_BYTES + 1)
        if len(xml) > MAX_XML_BYTES or b"<!DOCTYPE" in xml or b"<!ENTITY" in xml:
            raise Unreadable("The Word file could not be read. It may be damaged.")
        body = ElementTree.fromstring(xml).find(f"{_W}body")
    except (zipfile.BadZipFile, KeyError, ElementTree.ParseError, NotImplementedError, RuntimeError) as exc:
        raise Unreadable("The Word file could not be read. It may be damaged.") from exc

    document, heading = Document(), None
    for element in body if body is not None else ():
        if element.tag == f"{_W}tbl":
            rows = [
                " | ".join(
                    " ".join(filter(None, (_w_text(p) for p in cell.iter(f"{_W}p"))))
                    for cell in row.findall(f"{_W}tc")
                )
                for row in element.iter(f"{_W}tr")
            ]
            document.add("\n".join(r for r in rows if r.strip(" |")), heading, True)
            continue
        for paragraph in element.iter(f"{_W}p"):
            text = _w_text(paragraph)
            style = paragraph.find(f"{_W}pPr/{_W}pStyle")
            name = (style.get(f"{_W}val") or "").lower() if style is not None else ""
            if text and (name.startswith(("heading", "title")) or _heading(text)):
                heading = text
                document.title = document.title or text
            elif text:
                document.add(text, heading)
    return document


def _w_text(paragraph: ElementTree.Element) -> str:
    parts = []
    for node in paragraph.iter():
        if node.tag == f"{_W}t":
            parts.append(node.text or "")
        elif node.tag in (f"{_W}tab", f"{_W}br"):
            parts.append(" ")
    return "".join(parts).strip()


class _Page(HTMLParser):
    """The readable text of a web page. Never runs or loads anything in it."""

    HIDDEN = {"script", "style", "noscript", "template", "svg", "nav", "iframe", "select", "button", "form"}
    BREAKS = {
        "p", "div", "section", "article", "li", "ul", "ol", "br", "table", "main", "header", "footer", "dt", "dd",
        "blockquote", "address", "hr", "figcaption", "aside", "pre",
    }
    HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.document = Document()
        self._hidden: list[str] = []
        self._heading: str | None = None
        self._text: list[str] = []
        self._into = ""  # title / heading, while inside one
        self._rows: list[list[str]] | None = None

    def _take(self) -> str:
        text = re.sub(r"\s+", " ", "".join(self._text)).strip()
        self._text.clear()
        return text

    def _flush(self) -> None:
        if self._rows is None and self._into == "" and (text := self._take()):
            self.document.add(text, self._heading)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self.HIDDEN:
            self._hidden.append(tag)
        if self._hidden:
            return
        if tag == "title" and self.document.title is None:
            self._text.clear()
            self._into = "title"
        elif tag in self.HEADINGS and self._rows is None:
            self._flush()
            self._into = "heading"
        elif tag == "table" and self._rows is None:
            self._flush()
            self._rows = []
        elif self._rows is not None and tag == "tr":
            self._rows.append([])
            self._text.clear()
        elif self._rows is not None and tag in ("td", "th"):
            self._text.clear()
        elif tag in self.BREAKS:
            self._flush()
            self._text.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if self._hidden:
            if tag in self._hidden:
                del self._hidden[self._hidden.index(tag):]
            return
        if tag == "title" and self._into == "title":
            self.document.title, self._into = self._take(), ""
        elif tag in self.HEADINGS and self._into == "heading":
            self._heading, self._into = self._take() or self._heading, ""
        elif self._rows is not None and tag in ("td", "th"):
            if self._rows:
                self._rows[-1].append(self._take())
        elif self._rows is not None and tag == "table":
            rows = [" | ".join(row) for row in self._rows if any(row)]
            self._rows = None
            self._text.clear()
            self.document.add("\n".join(rows), self._heading, True)
        elif tag in self.BREAKS:
            self._flush()

    def handle_data(self, data: str) -> None:
        if not self._hidden:
            self._text.append(data)

    def close(self) -> None:
        super().close()
        if self._rows:
            self.handle_endtag("table")
        self._into = ""
        self._flush()


def _html(data: bytes) -> Document:
    declared = re.search(rb"charset=[\"']?([\w-]+)", data[:2048], re.I)
    page = _Page()
    page.feed(_decode(data, declared.group(1).decode("ascii") if declared else None))
    page.close()
    return page.document


def _limit() -> None:
    import resource

    for what, limit in ((resource.RLIMIT_CPU, CPU_S), (resource.RLIMIT_AS, MEMORY_BYTES)):
        with contextlib.suppress(ValueError, OSError):  # macOS has no limit on memory
            resource.setrlimit(what, (limit, limit))
    # If the container runs out of memory all the same, this goes and not the scheduler.
    with contextlib.suppress(OSError):
        Path("/proc/self/oom_score_adj").write_text("1000")


def read(data: bytes, kind: str) -> Reading:
    from control_plane.knowledge.chunk import split  # it imports this module

    document = parse(data, kind)
    pieces = split(document.blocks)
    if len(pieces) > MAX_PASSAGES:
        raise Unreadable(_TOO_MANY)
    return Reading(pieces, document.title)


def main() -> None:
    _limit()
    try:
        found = read(sys.stdin.buffer.read(), sys.argv[1])
        answer: dict[str, Any] = {"pieces": [(p.text, p.heading) for p in found.pieces], "title": found.title}
    except Unreadable as exc:
        answer = {"error": str(exc)}
    sys.stdout.buffer.write(json.dumps(answer, ensure_ascii=False).encode())


if __name__ == "__main__":
    main()
