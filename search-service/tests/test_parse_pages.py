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


def test_stitch_matches_the_page_boundary_contract():
    full, bounds = pages.stitch({3: "three", 1: "one", 2: "  "})
    assert full == "one\n\nthree"
    # Empty pages are skipped but never renumber later pages (the R4 fix).
    assert bounds == [{"page": 1, "end_pos": 3}, {"page": 3, "end_pos": 10}]
