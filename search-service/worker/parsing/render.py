"""The image path and the text layer, both through pdfium.

render(): a single-page PDF as a JPEG whose long edge is IMAGE_LONG_EDGE_PX
(spec 4.2 step 2: pages too large to send as a PDF).

text_layer(): the page's own text layer, as the evaluation reads it
(evaluation/parser-eval/score_text_layer.py). It is the fallback text and the
quality check's reference.
"""
import io

import pypdfium2 as pdfium

from worker.parsing import policy


class RenderError(RuntimeError):
    """The page cannot be rendered within the image limits."""


def _encode(img) -> bytes:
    for quality in (90, 80, 70, 60, 50):
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality)
        if buf.tell() <= policy.IMAGE_MAX_BYTES:
            return buf.getvalue()
    raise RenderError(f"page image exceeds {policy.IMAGE_MAX_BYTES} bytes even at JPEG quality 50")


def render(pdf: bytes) -> bytes:
    """JPEG of the page."""
    try:
        page = pdfium.PdfDocument(pdf)[0]
        scale = policy.IMAGE_LONG_EDGE_PX / max(page.get_size())
        img = page.render(scale=scale).to_pil().convert("RGB")
    except Exception as exc:  # noqa: BLE001: a damaged page is a render failure, not a crash
        raise RenderError(f"pdfium could not render the page: {type(exc).__name__}") from exc
    return _encode(img)


def text_layer(pdf: bytes) -> str:
    try:
        return pdfium.PdfDocument(pdf)[0].get_textpage().get_text_range() or ""
    except Exception:  # noqa: BLE001: no readable layer = no fallback text
        return ""
