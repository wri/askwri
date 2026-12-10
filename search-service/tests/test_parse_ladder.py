import pytest
from pydantic import SecretStr

from app.config import Settings
from worker.parsing import ladder, openrouter, policy, render
from worker.parsing.openrouter import Attempt
from worker.parsing.pages import SourcePage

LAYER = "layer 1 2 3 4 5"
PAGE = SourcePage(number=7, pdf=b"%PDF-page", layer_chars=900, blank=False)
BIG = SourcePage(number=8, pdf=b"x" * (policy.MAX_PAGE_PDF_BYTES + 1), layer_chars=900, blank=False)


def ok(text="1 2 3 4 5", finish="stop", cost=0.01):
    return Attempt(text=text, finish=finish, cost=cost, input_tokens=10, output_tokens=20, reasoning_tokens=5)


@pytest.fixture
def settings():
    return Settings(parse_backend="sonnet", openrouter_api_key=SecretStr("k"))


@pytest.fixture
def api(monkeypatch):
    class API:
        def __init__(self):
            self.replies, self.bodies, self.timeouts = [], [], []

        def __call__(self, settings, body, timeout=None):
            self.bodies.append(body)
            self.timeouts.append(timeout)
            r = self.replies.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
    a = API()
    monkeypatch.setattr(openrouter, "request", a)
    monkeypatch.setattr(render, "render", lambda pdf: b"JPEG-page")
    monkeypatch.setattr(render, "text_layer", lambda pdf: LAYER)
    return a


def kinds(api):
    return [b["messages"][0]["content"][0]["type"] for b in api.bodies]


def test_normal_page_is_one_pdf_request(settings, api):
    api.replies = [ok()]
    o = ladder.resolve(settings, PAGE)
    assert (o.status, o.method, o.text, o.attempts) == ("done", "pdf", "1 2 3 4 5", 1)
    assert kinds(api) == ["file"]
    assert o.quality == 1.0 and o.flags == []


def test_refusal_is_retried_once_then_falls_back_to_the_text_layer(settings, api):
    api.replies = [ok("", "refusal"), ok("", "refusal")]
    o = ladder.resolve(settings, PAGE)
    assert (o.status, o.method, o.text) == ("fallback", "text_layer", LAYER)
    assert "refusal" in o.error and o.flags == ["fallback"] and o.attempts == 2


def test_refusal_then_success(settings, api):
    api.replies = [ok("", "refusal"), ok()]
    assert ladder.resolve(settings, PAGE).status == "done"


def test_empty_output_on_a_page_with_text_is_retried(settings, api):
    api.replies = [ok(""), ok()]
    assert ladder.resolve(settings, PAGE).text == "1 2 3 4 5"


def test_length_gets_one_bigger_budget_retry_never_an_identical_one(settings, api):
    api.replies = [ok("half", "length"), ok()]
    o = ladder.resolve(settings, PAGE)
    assert o.status == "done" and o.method == "pdf"
    assert [b["max_tokens"] for b in api.bodies] == [policy.MAX_TOKENS, policy.LENGTH_RETRY_MAX_TOKENS]
    assert api.timeouts[1] == policy.LENGTH_RETRY_TIMEOUT_S


def test_length_twice_falls_back_to_the_text_layer(settings, api):
    api.replies = [ok("half", "length"), ok("half", "length")]
    o = ladder.resolve(settings, PAGE)
    assert (o.status, o.method, o.text) == ("fallback", "text_layer", LAYER)
    assert len(api.bodies) == 2


def test_length_retry_off_falls_back_at_once(api):
    s = Settings(parse_backend="sonnet", openrouter_api_key=SecretStr("k"), parse_length_retry=False)
    api.replies = [ok("half", "length")]
    assert ladder.resolve(s, PAGE).status == "fallback"
    assert len(api.bodies) == 1


def test_oversized_page_goes_as_an_image(settings, api):
    api.replies = [ok()]
    o = ladder.resolve(settings, BIG)
    assert (o.status, o.method) == ("done", "image")
    assert kinds(api) == ["image_url"]


def test_render_failure_falls_back(settings, api, monkeypatch):
    def boom(pdf):
        raise render.RenderError("too big")
    monkeypatch.setattr(render, "render", boom)
    o = ladder.resolve(settings, BIG)
    assert o.status == "fallback" and "too big" in o.error and api.bodies == []


@pytest.mark.parametrize("exc", [openrouter.FatalParseError("OpenRouter HTTP 402: credits"),
                                 openrouter.TransientParseError("HTTP 503 after 3 attempts")])
def test_fatal_and_transient_are_never_a_fallback(settings, api, exc):
    api.replies = [ok("", "refusal"), exc]
    with pytest.raises(type(exc)) as got:
        ladder.resolve(settings, PAGE)
    assert "page 7" in str(got.value)
    assert got.value.cost == pytest.approx(0.01)


def test_a_batch_result_is_used_without_a_new_request(settings, api):
    o = ladder.resolve(settings, PAGE, first=ok(cost=0.005))
    assert o.status == "done" and api.bodies == [] and o.attempts == 1 and o.cost == 0.005


def test_a_refused_batch_result_gets_one_real_time_retry(settings, api):
    api.replies = [ok()]
    o = ladder.resolve(settings, PAGE, first=ok("", "refusal", cost=0.0))
    assert o.status == "done" and len(api.bodies) == 1


def test_html_table_is_retried_once_and_the_better_reply_kept(settings, api):
    api.replies = [ok("<table><tr><td>1</td></tr></table>"), ok("| a |\n|---|\n| 1 2 3 4 5 |")]
    assert ladder.resolve(settings, PAGE).text.startswith("| a |")
    api.replies = [ok("<table>1</table>"), ok("<table>2</table>")]
    assert ladder.resolve(settings, PAGE).text == "<table>1</table>"


def test_a_discarded_html_table_retry_does_not_supply_the_finish(settings, api):
    api.replies = [ok("<table>1</table>"), ok("", "refusal")]
    o = ladder.resolve(settings, PAGE)
    assert (o.status, o.text, o.finish) == ("done", "<table>1</table>", "stop")


def test_wrapping_fence_is_removed(settings, api):
    api.replies = [ok("```markdown\n# T 1 2 3 4 5\n```")]
    assert ladder.resolve(settings, PAGE).text == "# T 1 2 3 4 5"


def test_low_numbers_kept_is_flagged_not_failed(settings, api):
    api.replies = [ok("no numbers at all")]
    o = ladder.resolve(settings, PAGE)
    assert o.status == "done" and o.flags == ["low_quality"] and o.quality == 0.0


def test_tokens_and_cost_add_up_across_attempts(settings, api):
    api.replies = [ok("", "refusal", cost=0.01), ok(cost=0.02)]
    o = ladder.resolve(settings, PAGE)
    assert o.cost == pytest.approx(0.03)
    assert (o.input_tokens, o.output_tokens, o.reasoning_tokens) == (20, 40, 10)
