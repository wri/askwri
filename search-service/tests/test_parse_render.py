import io

from PIL import Image

from tests.test_parse_pages import _pdf
from worker.parsing import pages, policy, render


def _one_page(kind="text") -> bytes:
    return pages.split_pages(_pdf(kind))[0].pdf


def test_render_is_a_jpeg_with_the_configured_long_edge():
    img = Image.open(io.BytesIO(render.render(_one_page())))
    assert img.format == "JPEG"
    assert max(img.size) == policy.IMAGE_LONG_EDGE_PX


def test_render_respects_the_byte_cap(monkeypatch):
    monkeypatch.setattr(policy, "IMAGE_MAX_BYTES", 200)
    import pytest
    with pytest.raises(render.RenderError):
        render.render(_one_page("drawing"))


def test_text_layer_reads_the_page_text():
    assert "Emissions fell 4.5 percent" in render.text_layer(_one_page())


def test_text_layer_of_garbage_is_empty_not_an_error():
    assert render.text_layer(b"not a pdf") == ""
