"""Documents of an invented school, and reading them without a website or an embedder."""

from __future__ import annotations

import io
import zipfile

from control_plane.knowledge.feature import FEATURE
from control_plane.jobs.runner import JobRunner

BROCHURE = """\
# Fees
Tuition fee for Class 9 is Rs 41,500 per year.
Tuition fee for Class 10 is Rs 45,750 per year, payable in two instalments.
A sibling discount of 12.5% applies to the second child.

# Admissions
Admissions for 2027 close on 15 March 2027.
Bring the birth certificate and two photographs.

# Timings
The school is open Monday to Saturday, 7:45 am to 1:50 pm.

# Transport
School buses run on 12 routes across Lucknow. Transport costs Rs 1,200 per month.
"""

HINDI = """\
# फीस
कक्षा 5 की वार्षिक फीस 32,400 रुपये है।

# प्रवेश
प्रवेश की अंतिम तिथि 20 अप्रैल 2027 है।
"""


def pdf(pages: list[list[tuple[int, int, str]]]) -> bytes:
    """A small PDF: per page, ``(x, y, text)``."""
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>", b""]
    font = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"
    kids = []
    for lines in pages:
        stream = b"".join(f"BT /F1 11 Tf {x} {y} Td ({t}) Tj ET\n".encode() for x, y, t in lines)
        objects.append(b"<< /Length %d >>\nstream\n%sendstream" % (len(stream), stream))
        objects.append(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents %d 0 R "
            b"/Resources << /Font << /F1 %s >> >> >>" % (len(objects), font)
        )
        kids.append(b"%d 0 R" % len(objects))
    objects[1] = b"<< /Type /Pages /Count %d /Kids [%s] >>" % (len(kids), b" ".join(kids))
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for n, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (n, body)
    start = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer << /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF" % (len(objects) + 1, start)
    return bytes(out)


def docx(body: str) -> bytes:
    """A Word file around ``<w:p>`` and ``<w:tbl>`` elements."""
    space = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    xml = f'<?xml version="1.0"?><w:document xmlns:w="{space}"><w:body>{body}</w:body></w:document>'
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("word/document.xml", xml)
    return out.getvalue()


async def read_everything() -> None:
    """What the scheduler's slow runner does."""
    await JobRunner(FEATURE.slow_jobs, slots=1).drain()
