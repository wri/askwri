import pytest
from pydantic import SecretStr

from app.config import Settings
from worker.parsing import document, openrouter, policy

ROUTE = "anthropic/claude-sonnet-5.5"
BODY = policy.openrouter_body(ROUTE, b"%PDF-page")


class Resp:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code, self._body, self.headers = status, body or {}, headers or {}
        self.text = str(body)

    def json(self):
        return self._body


def ok(text, finish="end_turn", model=ROUTE, provider="Anthropic", cost=0.02,
       completion=100, reasoning=10):
    return Resp(200, {"model": model, "provider": provider,
                      "usage": {"cost": cost, "prompt_tokens": 900, "completion_tokens": completion,
                                "completion_tokens_details": {"reasoning_tokens": reasoning}},
                      "choices": [{"finish_reason": "stop", "native_finish_reason": finish,
                                   "message": {"content": text}}]})


class FakeAPI:
    def __init__(self, *responses):
        self.responses, self.bodies, self.headers, self.timeouts = list(responses), [], [], []

    def post(self, url, headers=None, json=None, timeout=None):
        assert url == openrouter.API
        self.bodies.append(json)
        self.headers.append(headers)
        self.timeouts.append(timeout)
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


@pytest.fixture
def settings():
    return Settings(parse_backend="sonnet", openrouter_api_key=SecretStr("sk-or-test"),
                    parse_page_attempts=3)


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(openrouter.time, "sleep", lambda s: None)


def install(monkeypatch, *responses):
    api = FakeAPI(*responses)
    monkeypatch.setattr(openrouter.requests, "post", api.post)
    return api


def test_sends_the_body_with_the_real_key_and_returns_an_attempt(monkeypatch, settings):
    api = install(monkeypatch, ok("# Title"))
    a = openrouter.request(settings, BODY)
    assert (a.text, a.finish, a.cost) == ("# Title", "stop", 0.02)
    assert (a.input_tokens, a.output_tokens, a.reasoning_tokens) == (900, 100, 10)
    assert api.bodies[0] == BODY
    assert api.headers[0]["Authorization"] == "Bearer sk-or-test"
    assert api.timeouts[0] == settings.parse_page_timeout_s


def test_timeout_override(monkeypatch, settings):
    api = install(monkeypatch, ok("t"))
    openrouter.request(settings, BODY, timeout=900.0)
    assert api.timeouts[0] == 900.0


@pytest.mark.parametrize("native,finish", [("end_turn", "stop"), ("stop_sequence", "stop"),
                                           ("max_tokens", "length"), ("refusal", "refusal")])
def test_finish_is_mapped_and_returned_not_raised(monkeypatch, settings, native, finish):
    install(monkeypatch, ok("x", finish=native))
    assert openrouter.request(settings, BODY).finish == finish


def test_retries_429_then_succeeds(monkeypatch, settings):
    install(monkeypatch, Resp(429, headers={"Retry-After": "1"}), ok("text"))
    assert openrouter.request(settings, BODY).text == "text"


def test_network_error_then_success(monkeypatch, settings):
    install(monkeypatch, openrouter.requests.ConnectionError("reset"), ok("text"))
    assert openrouter.request(settings, BODY).text == "text"


def test_non_json_200_is_transient(monkeypatch, settings):
    class BadJson(Resp):
        def json(self):
            raise ValueError("expecting value")
    install(monkeypatch, BadJson(200), ok("recovered"))
    assert openrouter.request(settings, BODY).text == "recovered"


def test_exhausted_transient_raises_transient_not_a_page_problem(monkeypatch, settings):
    install(monkeypatch, Resp(503), Resp(503), Resp(503))
    with pytest.raises(openrouter.TransientParseError, match="503"):
        openrouter.request(settings, BODY)


def test_no_backoff_after_the_last_attempt(monkeypatch):
    s = Settings(parse_backend="sonnet", openrouter_api_key=SecretStr("k"), parse_page_attempts=2)
    sleeps = []
    monkeypatch.setattr(openrouter.time, "sleep", sleeps.append)
    install(monkeypatch, Resp(503), Resp(503))
    with pytest.raises(openrouter.TransientParseError):
        openrouter.request(s, BODY)
    assert len(sleeps) <= 1


@pytest.mark.parametrize("status", [400, 401, 402, 403, 404])
def test_non_retryable_status_is_fatal_at_once(monkeypatch, settings, status):
    api = install(monkeypatch, Resp(status, {"error": {"message": "no"}}), ok("never"))
    with pytest.raises(openrouter.FatalParseError):
        openrouter.request(settings, BODY)
    assert len(api.bodies) == 1


def test_fatal_error_never_carries_the_upstream_body(monkeypatch, settings):
    secret = "sk-or-fake-leaked-credential-12345"
    install(monkeypatch, Resp(400, {"error": {"message": "no"}, "echo": secret}))
    with pytest.raises(openrouter.FatalParseError) as exc:
        openrouter.request(settings, BODY)
    assert "no" in str(exc.value) and secret not in str(exc.value)


def test_another_provider_or_model_is_fatal_and_reports_its_cost(monkeypatch, settings):
    install(monkeypatch, ok("t", provider="SomeHost", cost=0.02))
    with pytest.raises(openrouter.FatalParseError, match="provider") as exc:
        openrouter.request(settings, BODY)
    assert exc.value.cost == 0.02
    install(monkeypatch, ok("t", model="anthropic/claude-sonnet-5"))
    with pytest.raises(openrouter.FatalParseError, match="served"):
        openrouter.request(settings, BODY)


def test_missing_key_refuses_to_start():
    with pytest.raises(SystemExit, match="OPENROUTER_API_KEY"):
        document.check_parse_config(Settings(parse_backend="sonnet", openrouter_api_key=SecretStr("")))
    document.check_parse_config(Settings(parse_backend="pypdf"))


def test_model_route_mismatch_refuses_to_start():
    with pytest.raises(SystemExit, match="PARSE_MODEL.*PARSE_OPENROUTER_MODEL"):
        document.check_parse_config(
            Settings(parse_backend="sonnet", openrouter_api_key=SecretStr("sk-or-test"),
                     parse_model="claude-sonnet-5-5", parse_openrouter_model="anthropic/claude-sonnet-4"))


def test_default_model_pair_passes_the_config_check():
    document.check_parse_config(Settings(parse_backend="sonnet", openrouter_api_key=SecretStr("sk-or-test")))


def generation_error(code, *, top_level=False):
    response = ok("partial output", finish="error")
    error = {"code": code, "message": "provider failed"}
    if top_level:
        response._body = {"id": "gen-test", "error": error}
    else:
        response._body["choices"][0]["error"] = error
    return response


def test_http_200_top_level_provider_error_retries(monkeypatch, settings):
    install(monkeypatch, generation_error(503, top_level=True), ok("recovered"))
    assert openrouter.request(settings, BODY).text == "recovered"


def test_http_200_choice_provider_errors_never_become_fallback(monkeypatch, settings):
    from worker.parsing import ladder, render
    from worker.parsing.pages import SourcePage
    install(monkeypatch, *(generation_error(503) for _ in range(3)))
    monkeypatch.setattr(render, "text_layer", lambda pdf: "layer text")
    with pytest.raises(openrouter.TransientParseError, match="503") as exc:
        ladder.resolve(settings, SourcePage(1, b"pdf", 900, False))
    assert exc.value.cost == pytest.approx(0.06)


def test_http_200_choice_fatal_error_stops_at_once(monkeypatch, settings):
    api = install(monkeypatch, generation_error(402), ok("must not retry"))
    with pytest.raises(openrouter.FatalParseError, match="402") as exc:
        openrouter.request(settings, BODY)
    assert len(api.bodies) == 1
    assert exc.value.cost == 0.02
