import io

from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from worker.parsing import pages


def _pdf(*kinds: str) -> bytes:
    """One page per kind: 'text' (Helvetica text), 'blank', 'drawing' (vector
    shapes, no text: a chart with no labels must NOT count as blank)."""
    w = PdfWriter()
    for kind in kinds:
        page = w.add_blank_page(300, 300)
        if kind == "blank":
            continue
        stream = DecodedStreamObject()
        if kind == "text":
            font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                                     NameObject("/Subtype"): NameObject("/Type1"),
                                     NameObject("/BaseFont"): NameObject("/Helvetica")})
            page[NameObject("/Resources")] = DictionaryObject({
                NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
            stream.set_data(b"BT /F1 12 Tf 20 150 Td (Emissions fell 4.5 percent) Tj ET")
        else:
            stream.set_data(b"0 0 1 rg " + b" ".join(
                f"{x} {x} 40 40 re f".encode() for x in range(10, 250, 20)))
        page[NameObject("/Contents")] = w._add_object(stream)
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


def test_split_keeps_every_page_with_its_original_number():
    got = pages.split_pages(_pdf("text", "blank", "drawing", "text"))
    assert [p.number for p in got] == [1, 2, 3, 4]
    for p in got:
        assert len(PdfReader(io.BytesIO(p.pdf)).pages) == 1


def test_blank_only_when_no_text_no_images_and_no_drawing():
    got = pages.split_pages(_pdf("text", "blank", "drawing"))
    assert [p.blank for p in got] == [False, True, False]
    assert got[0].layer_chars > 0 and got[1].layer_chars == 0


def test_corrupt_content_stream_is_not_blank_and_split_survives(monkeypatch):
    """A content stream that raises on read is a page to send (not blank), and
    one unreadable stream must not stop the other pages from splitting."""
    import pypdf.generic as generic

    w = PdfWriter()
    w.add_blank_page(300, 300)               # page 1: an ordinary blank page
    p2 = w.add_blank_page(300, 300)          # page 2: the corrupt one
    stream = DecodedStreamObject()
    stream.set_data(b"0 0 1 rg detonate 10 10 40 40 re f")
    p2[NameObject("/Contents")] = w._add_object(stream)
    buf = io.BytesIO()
    w.write(buf)

    real = generic.ContentStream.get_data

    def detonating(self):
        data = real(self)
        if b"detonate" in data:
            raise RuntimeError("corrupt stream")
        return data

    monkeypatch.setattr(generic.ContentStream, "get_data", detonating)
    got = pages.split_pages(buf.getvalue())
    assert [p.blank for p in got] == [True, False]


def test_stitch_matches_the_page_boundary_contract():
    full, bounds = pages.stitch({3: "three", 1: "one", 2: "  "})
    assert full == "one\n\nthree"
    # Empty pages are skipped but never renumber later pages (the R4 fix).
    assert bounds == [{"page": 1, "end_pos": 3}, {"page": 3, "end_pos": 10}]


def test_iter_pages_yields_one_page_at_a_time():
    import types
    it = pages.iter_pages(_pdf("text", "blank", "drawing"))
    assert isinstance(it, types.GeneratorType)
    first = next(it)
    assert first.number == 1 and not first.blank
    assert [p.number for p in it] == [2, 3]


def test_split_pages_is_iter_pages_as_a_list():
    data = _pdf("text", "drawing")
    assert pages.split_pages(data) == list(pages.iter_pages(data))


def test_iter_pages_writes_only_one_page_before_yielding(monkeypatch):
    made = []

    class Counting(PdfWriter):
        def add_page(self, page):
            made.append(1)
            return super().add_page(page)

    monkeypatch.setattr(pages, "PdfWriter", Counting)
    it = pages.iter_pages(_pdf("text", "blank", "drawing"))
    next(it)
    assert len(made) == 1
    next(it)
    assert len(made) == 2
