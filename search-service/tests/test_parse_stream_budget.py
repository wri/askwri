"""The pypdf backend must survive content streams that exceed pypdf's own
2M-token parsing budget.

Regression for the ask-hin0 job (2026-12-09): an InDesign export positions
every glyph, so page 25's content stream needed ~4.8M tokens against a 22 MB
stream. pypdf's default `stream_parsing_work_maximum_count` is 2_000_000, so
`extract_text()` raised LimitReachedError, llama_index's tenacity wrapper
turned it into RetryError, and the whole document failed after 3 attempts —
even though 83 of 84 pages parsed fine.

The fix raises the budget through `apply_configuration` and names the knob in
the error when a stream still exceeds it.
"""
import io

import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from app.config import get_settings


@pytest.fixture(autouse=True)
def _clear_settings_cache():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _pdf_with_ops(n_ops: int) -> bytes:
    """A one-page PDF whose content stream has ~n_ops operators.

    A real text run is included so the page is not blank: extract_text must
    actually parse the stream, not skip it.
    """
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    page = writer.pages[0]
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    font_ref = writer._add_object(font)
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref}),
    })
    stream = DecodedStreamObject()
    stream.set_data(b"BT /F1 12 Tf 72 720 Td (hi) Tj ET\n" + b"q\n" + b"Q\n" * n_ops)
    page[NameObject("/Contents")] = writer._add_object(stream)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def test_default_budget_rejects_a_large_stream():
    """The premise: pypdf's own default is what failed. If this ever stops
    raising, the regression test below is no longer proving anything."""
    from pypdf.errors import LimitReachedError

    content = _pdf_with_ops(3_000_000)
    with pytest.raises(LimitReachedError):
        PdfReader(io.BytesIO(content)).pages[0].extract_text()


def test_parse_pypdf_raises_the_budget(monkeypatch):
    """A stream over pypdf's default parses under the configured budget."""
    from worker.stages import parse

    monkeypatch.setenv("PARSE_PYPDF_STREAM_BUDGET", "20000000")
    full_text, boundaries = parse._parse_pdf_pypdf(_pdf_with_ops(3_000_000))
    assert full_text == "hi"
    assert boundaries == [{"page": 1, "end_pos": 2}]


def test_budget_is_configurable_and_defaults_above_pypdf(monkeypatch):
    monkeypatch.delenv("PARSE_PYPDF_STREAM_BUDGET", raising=False)
    assert get_settings().parse_pypdf_stream_budget == 20_000_000
    monkeypatch.setenv("PARSE_PYPDF_STREAM_BUDGET", "5000000")
    get_settings.cache_clear()
    assert get_settings().parse_pypdf_stream_budget == 5_000_000


def test_exhausted_budget_names_the_knob(monkeypatch):
    """A stream that still exceeds the budget must fail with an actionable
    message, not pypdf's bare 'Reached maximum number of tokens per stream'
    wrapped in tenacity's RetryError."""
    from worker.stages import parse

    monkeypatch.setenv("PARSE_PYPDF_STREAM_BUDGET", "1000")
    with pytest.raises(RuntimeError) as excinfo:
        parse._parse_pdf_pypdf(_pdf_with_ops(3_000_000))
    message = str(excinfo.value)
    assert "PARSE_PYPDF_STREAM_BUDGET=1000" in message
    assert "PARSE_BACKEND=sonnet" in message
