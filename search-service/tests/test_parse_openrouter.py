import logging

import pytest
from pydantic import SecretStr

from app.config import Settings
from worker.parsing import document, openrouter, policy
from worker.parsing.pages import SourcePage

ROUTE = "anthropic/claude-sonnet-5.5"


class Resp:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code, self._body, self.headers = status, body or {}, headers or {}
        self.text = str(body)

    def json(self):
        return self._body


def ok(text, finish="end_turn", model=ROUTE, provider="Anthropic", cost=0.02):
    return Resp(200, {"model": model, "provider": provider, "usage": {"cost": cost},
                      "choices": [{"finish_reason": "stop", "native_finish_reason": finish,
                                   "message": {"content": text}}]})


class FakeAPI:
    def __init__(self, *responses):
        self.responses, self.bodies, self.headers = list(responses), [], []

    def post(self, url, headers=None, json=None, timeout=None):
        assert url == openrouter.API
        self.bodies.append(json)
        self.headers.append(headers)
        return self.responses.pop(0)


@pytest.fixture
def settings():
    return Settings(parse_backend="sonnet", openrouter_api_key=SecretStr("sk-or-test"),
                    parse_page_attempts=3)


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(openrouter.time, "sleep", lambda s: None)


PAGE = SourcePage(number=4, pdf=b"%PDF-page", layer_chars=900, blank=False)


def install(monkeypatch, *responses):
    api = FakeAPI(*responses)
    monkeypatch.setattr(openrouter.requests, "post", api.post)
    return api


def test_sends_the_policy_body_with_the_real_key(monkeypatch, settings):
    api = install(monkeypatch, ok("# Title"))
    assert openrouter.parse_page(settings, PAGE) == ("# Title", 0.02)
    assert api.bodies[0] == policy.openrouter_body(ROUTE, PAGE.pdf)
    assert api.headers[0]["Authorization"] == "Bearer sk-or-test"


def test_retries_429_then_succeeds(monkeypatch, settings):
    install(monkeypatch, Resp(429, headers={"Retry-After": "1"}), ok("text"))
    assert openrouter.parse_page(settings, PAGE)[0] == "text"


def test_no_backoff_after_the_last_attempt(monkeypatch):
    """An exhausted page must not sleep up to 60s for a retry that never comes."""
    settings = Settings(parse_backend="sonnet", openrouter_api_key=SecretStr("sk-or-test"),
                        parse_page_attempts=2)
    sleeps = []
    monkeypatch.setattr(openrouter.time, "sleep", sleeps.append)
    install(monkeypatch, Resp(503), Resp(503))
    with pytest.raises(openrouter.PageError):
        openrouter.parse_page(settings, PAGE)
    assert len(sleeps) <= 1


def test_non_json_200_body_is_retried(monkeypatch, settings):
    class BadJson(Resp):
        def json(self):
            raise ValueError("expecting value")

    install(monkeypatch, BadJson(200), ok("recovered"))
    assert openrouter.parse_page(settings, PAGE)[0] == "recovered"


def test_page_error_carries_what_was_already_billed(monkeypatch):
    settings = Settings(parse_backend="sonnet", openrouter_api_key=SecretStr("sk-or-test"),
                        parse_page_attempts=2)
    install(monkeypatch, ok("half", finish="max_tokens", cost=0.02),
           ok("", finish="refusal", cost=0.01))
    with pytest.raises(openrouter.PageError) as exc:
        openrouter.parse_page(settings, PAGE)
    assert exc.value.cost == pytest.approx(0.03)


@pytest.mark.parametrize("status", [400, 401, 402, 403, 404])
def test_non_retryable_status_stops_at_once(monkeypatch, settings, status):
    api = install(monkeypatch, Resp(status, {"error": {"message": "no"}}), ok("never"))
    with pytest.raises(openrouter.FatalParseError):
        openrouter.parse_page(settings, PAGE)
    assert len(api.bodies) == 1


def test_fatal_error_names_the_page_not_the_upstream_body(monkeypatch, settings):
    secret = "sk-or-fake-leaked-credential-12345"
    install(monkeypatch, Resp(400, {"error": {"message": "no"}, "echo": secret}))
    with pytest.raises(openrouter.FatalParseError) as exc:
        openrouter.parse_page(settings, PAGE)
    assert "page 4" in str(exc.value)
    assert "no" in str(exc.value)
    assert secret not in str(exc.value)


def test_another_provider_or_model_is_fatal(monkeypatch, settings):
    install(monkeypatch, ok("t", provider="SomeHost"))
    with pytest.raises(openrouter.FatalParseError, match="provider"):
        openrouter.parse_page(settings, PAGE)
    install(monkeypatch, ok("t", model="anthropic/claude-sonnet-5"))
    with pytest.raises(openrouter.FatalParseError, match="served"):
        openrouter.parse_page(settings, PAGE)


def test_truncation_retries_then_fails_the_page(monkeypatch, settings):
    install(monkeypatch, *[ok("half", finish="max_tokens")] * 3)
    with pytest.raises(openrouter.PageError, match="page 4"):
        openrouter.parse_page(settings, PAGE)


def test_refusal_is_a_page_failure_not_a_fallback(monkeypatch, settings):
    install(monkeypatch, *[ok("", finish="refusal")] * 3)
    with pytest.raises(openrouter.PageError, match="refusal"):
        openrouter.parse_page(settings, PAGE)


def test_empty_output_on_a_page_with_text_is_retried(monkeypatch, settings):
    install(monkeypatch, ok(""), ok("recovered"))
    assert openrouter.parse_page(settings, PAGE)[0] == "recovered"


def test_html_table_is_retried_once_then_kept(monkeypatch, settings):
    install(monkeypatch, ok("<table></table>"), ok("<table>2</table>"))
    assert openrouter.parse_page(settings, PAGE)[0] == "<table>2</table>"
    install(monkeypatch, ok("<table></table>"), ok("| a |\n|---|\n| 1 |"))
    assert openrouter.parse_page(settings, PAGE)[0].startswith("| a |")


def test_wrapping_fence_is_removed(monkeypatch, settings):
    install(monkeypatch, ok("```markdown\n# T\n```"))
    assert openrouter.parse_page(settings, PAGE)[0] == "# T"


def _pages(n, blank=()):
    return [SourcePage(i, b"%PDF-" + bytes([i]), 900, i in blank) for i in range(1, n + 1)]


def test_document_stitches_by_page_number_and_skips_blanks(monkeypatch, settings):
    monkeypatch.setattr(document, "get_settings", lambda: settings)
    monkeypatch.setattr(document, "split_pages", lambda c: _pages(4, blank={2}))
    sent = []

    def fake(s, p):
        sent.append(p.number)
        return f"text {p.number}", 0.01
    monkeypatch.setattr(document, "parse_page", fake)
    full, bounds = document.parse_document(b"%PDF-")
    assert sorted(sent) == [1, 3, 4]
    assert full == "text 1\n\ntext 3\n\ntext 4"
    assert [b["page"] for b in bounds] == [1, 3, 4]


def test_one_failed_page_fails_the_document(monkeypatch, settings):
    monkeypatch.setattr(document, "get_settings", lambda: settings)
    monkeypatch.setattr(document, "split_pages", lambda c: _pages(3))

    def fake(s, p):
        if p.number == 2:
            raise openrouter.PageError("page 2: refusal")
        return "ok", 0.0
    monkeypatch.setattr(document, "parse_page", fake)
    with pytest.raises(openrouter.PageError, match="page 2"):
        document.parse_document(b"%PDF-")


def test_failed_document_still_logs_its_spend(monkeypatch, settings, caplog):
    monkeypatch.setattr(document, "get_settings", lambda: settings)
    monkeypatch.setattr(document, "split_pages", lambda c: _pages(3))

    def fake(s, p):
        if p.number == 2:
            raise openrouter.PageError("page 2: refusal")
        return "ok", 0.01
    monkeypatch.setattr(document, "parse_page", fake)
    with caplog.at_level(logging.INFO, logger="worker.parsing.document"):
        with pytest.raises(openrouter.PageError):
            document.parse_document(b"%PDF-")
    assert "billed" in caplog.text


def test_oversized_page_is_refused_before_any_call(monkeypatch, settings):
    monkeypatch.setattr(document, "get_settings", lambda: settings)
    big = SourcePage(1, b"x" * (policy.MAX_PAGE_PDF_BYTES + 1), 900, False)
    monkeypatch.setattr(document, "split_pages", lambda c: [big])
    monkeypatch.setattr(document, "parse_page", lambda s, p: pytest.fail("called"))
    with pytest.raises(RuntimeError, match="page 1 is"):
        document.parse_document(b"%PDF-")


def test_missing_key_refuses_to_start():
    with pytest.raises(SystemExit, match="OPENROUTER_API_KEY"):
        document.check_parse_config(Settings(parse_backend="sonnet", openrouter_api_key=SecretStr("")))
    document.check_parse_config(Settings(parse_backend="pypdf"))  # no key needed


def test_model_route_mismatch_refuses_to_start():
    with pytest.raises(SystemExit, match="PARSE_MODEL.*PARSE_OPENROUTER_MODEL"):
        document.check_parse_config(
            Settings(parse_backend="sonnet", openrouter_api_key=SecretStr("sk-or-test"),
                     parse_model="claude-sonnet-5-5",
                     parse_openrouter_model="anthropic/claude-sonnet-4"))


def test_default_model_pair_passes_the_config_check():
    document.check_parse_config(Settings(parse_backend="sonnet", openrouter_api_key=SecretStr("sk-or-test")))

def test_fatal_error_carries_the_cost_of_attempts_already_billed(monkeypatch, settings):
    """A page that billed one failed attempt then hit a fatal error must report
    that spend, or a failed document's cost vanishes from the log."""
    install(monkeypatch, ok("half", finish="max_tokens", cost=0.02), Resp(400, {"error": {"message": "no"}}))
    with pytest.raises(openrouter.FatalParseError) as exc:
        openrouter.parse_page(settings, PAGE)
    assert exc.value.cost == 0.02
    assert "page 4" in str(exc.value)


def test_failed_document_counts_the_failing_pages_cost(monkeypatch, settings, caplog):
    monkeypatch.setattr(document, "get_settings", lambda: settings)
    monkeypatch.setattr(document, "split_pages", lambda c: _pages(2))

    def fake(s, p):
        if p.number == 2:
            err = openrouter.PageError("page 2: refusal")
            err.cost = 0.03
            raise err
        return "ok", 0.01

    monkeypatch.setattr(document, "parse_page", fake)
    with caplog.at_level("INFO"):
        with pytest.raises(openrouter.PageError):
            document.parse_document(b"%PDF-")
    assert "billed $0.0400" in caplog.text


def test_failed_document_counts_pages_still_in_flight(monkeypatch, settings, caplog):
    """A failure must not hide the spend of pages already billed on other threads."""
    import time
    monkeypatch.setattr(document, "get_settings", lambda: settings)
    monkeypatch.setattr(document, "split_pages", lambda c: _pages(3))

    def fake(s, p):
        if p.number == 2:
            err = openrouter.PageError("page 2: refusal")
            err.cost = 0.03
            raise err
        if p.number == 1:
            time.sleep(0.05)
            return "slow", 0.01
        return "ok", 0.02

    monkeypatch.setattr(document, "parse_page", fake)
    with caplog.at_level("INFO"):
        with pytest.raises(openrouter.PageError):
            document.parse_document(b"%PDF-")
    assert "billed $0.0600" in caplog.text


def test_wrong_provider_response_still_reports_its_billed_cost(monkeypatch, settings):
    """A 200 served by the wrong host is billed; the fatal must carry the cost."""
    install(monkeypatch, ok("t", provider="SomeHost", cost=0.02))
    with pytest.raises(openrouter.FatalParseError) as exc:
        openrouter.parse_page(settings, PAGE)
    assert exc.value.cost == 0.02
