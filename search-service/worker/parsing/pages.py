"""Split a PDF into the single-page PDFs the parse policy sends, and stitch the
page texts back into the stage's (full_text, page_boundaries) contract.

The split is the parser evaluation's own (pypdf PdfWriter, one page at a time:
evaluation/parser-eval/build_set.py), so production sends what was measured.
Page numbers are the ORIGINAL document's, so citations point at the right page.
"""
import io
from dataclasses import dataclass

from pypdf import PdfReader, PdfWriter

# Blank = no text layer, no image/form XObjects, and a content stream at most
# this long: nothing a model could transcribe. Vector charts and photo pages
# are NOT blank and are always sent.
BLANK_MAX_STREAM_BYTES = 64


@dataclass(frozen=True)
class SourcePage:
    number: int        # 1-based page number in the original document
    pdf: bytes         # that page alone, as a PDF
    layer_chars: int   # characters in the page's own text layer
    blank: bool        # nothing to transcribe; not sent to the model


def _layer_chars(page) -> int:
    try:
        return len((page.extract_text() or "").strip())
    except Exception:  # noqa: BLE001: a damaged text layer is still a page to send
        return 0


def _is_blank(page, layer_chars: int) -> bool:
    if layer_chars:
        return False
    resources = page.get("/Resources")
    resources = resources.get_object() if resources is not None else {}
    if resources.get("/XObject"):
        return False
    try:
        contents = page.get_contents()
        data = contents.get_data() if contents is not None else b""
    except Exception:  # noqa: BLE001: an unreadable stream is still a page to send
        return False
    return len(data.strip()) <= BLANK_MAX_STREAM_BYTES


def split_pages(content: bytes) -> list[SourcePage]:
    reader = PdfReader(io.BytesIO(content))
    out = []
    for number, page in enumerate(reader.pages, start=1):
        chars = _layer_chars(page)
        writer = PdfWriter()
        writer.add_page(page)
        buf = io.BytesIO()
        writer.write(buf)
        out.append(SourcePage(number, buf.getvalue(), chars, _is_blank(page, chars)))
    return out


def stitch(texts: dict[int, str]) -> tuple[str, list]:
    """{page number: text} -> (full_text, boundaries). Same join as every
    backend before it: blank-line separated, empty pages skipped without
    renumbering the rest."""
    page_texts, boundaries, pos = [], [], 0
    for number in sorted(texts):
        text = (texts[number] or "").strip()
        if text:
            page_texts.append(text)
            pos += len(text) + 2
            boundaries.append({"page": number, "end_pos": pos - 2})
    return "\n\n".join(page_texts), boundaries
