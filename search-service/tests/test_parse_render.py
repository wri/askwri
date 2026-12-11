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


def test_parallel_ladder_helpers_never_enter_pdfium_concurrently(monkeypatch):
    """PDFium forbids overlapping calls even for independent documents."""
    import contextlib
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor

    active = maximum = 0
    counter_lock = threading.Lock()
    start = threading.Barrier(8)

    @contextlib.contextmanager
    def native_call():
        nonlocal active, maximum
        with counter_lock:
            active += 1
            maximum = max(maximum, active)
        try:
            time.sleep(0.005)  # ctypes releases the GIL during native calls
            yield
        finally:
            with counter_lock:
                active -= 1

    class Pdf:
        def __init__(self, data):
            with native_call():
                pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.close()

        def close(self):
            with native_call():
                pass

        def __getitem__(self, index):
            return self

        def get_size(self):
            with native_call():
                return (100, 100)

        def render(self, scale):
            with native_call():
                return self

        def to_pil(self):
            return Image.new("RGB", (10, 10))

        def get_textpage(self):
            return self

        def get_text_range(self):
            with native_call():
                return "page text"

    monkeypatch.setattr(render.pdfium, "PdfDocument", Pdf)

    def resolve(i):
        start.wait()
        return render.render(b"pdf") if i % 2 else render.text_layer(b"pdf")

    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(resolve, range(8)))
    assert all(results)
    assert maximum == 1, "render and text_layer must share a PDFium mutex"
