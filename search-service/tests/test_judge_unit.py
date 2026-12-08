"""Unit tests for the metadata judge's pure logic and its OpenRouter transport.
No database, no network."""
import pytest

from worker.judge import (
    JudgeError, build_questions, doc_score, parse_answers, redact_pii, weakest_field,
)

_VALUES = {
    "title": "Business Air Travel and Climate",
    "title_en": "Business Air Travel and Climate",
    "authors": "Hernandez, Mindy; Xu, Shengyin",
    "doi": "10.46830/wriwp.20.00148",
    "year_published": 2021,
    "article_type": "Working Paper",
    "wri_primary_office": "WRI Global",
}


class TestBuildQuestions:
    def test_one_noul_per_asked_field_with_value_in_instructions(self):
        questions, _ = build_questions(_VALUES, {}, None)
        for f, q in questions.items():
            assert q["type"] == "noul"
            assert set(q["criteria"]) == {"true", "false"}
        assert "Hernandez, Mindy; Xu, Shengyin" in questions["authors"]["instructions"]
        assert "10.46830/wriwp.20.00148" in questions["doi"]["instructions"]

    def test_empty_value_asks_the_absence_question(self):
        values = {**_VALUES, "doi": None, "authors": "  "}
        questions, _ = build_questions(values, {}, None)
        assert "no DOI" in questions["doi"]["instructions"]
        assert "no authors" in questions["authors"]["instructions"]

    def test_trusted_provenance_is_skipped(self):
        questions, skipped = build_questions(
            _VALUES, {"authors": "human", "doi": "external", "title": "llm"}, None)
        assert "authors" not in questions and "doi" not in questions
        assert "title" in questions
        assert skipped["authors"] == "human" and skipped["doi"] == "external"

    def test_braces_in_a_value_are_not_format_fields(self):
        questions, _ = build_questions({**_VALUES, "title": "A {weird} title"}, {}, None)
        assert "A {weird} title" in questions["title"]["instructions"]


class TestJudgedScope:
    def test_only_the_four_verifiable_fields_are_asked(self):
        questions, skipped = build_questions(_VALUES, {}, None)
        assert list(questions) == ["title", "title_en", "authors", "doi"]
        assert skipped == {"year_published": "not judged", "article_type": "not judged",
                           "wri_primary_office": "not judged"}

    def test_fetched_fields_keep_their_provenance_reason(self):
        _, skipped = build_questions(_VALUES, {"doi": "human"}, None)
        assert skipped["doi"] == "human"

    def test_a_value_carrying_an_email_is_redacted_in_the_question(self):
        # The guardrail scans the whole request, questions included: an author list
        # with a contact address in it must not reach OpenRouter raw.
        questions, _ = build_questions(
            {**_VALUES, "authors": "Hernandez, Mindy; mindy@wri.org"}, {}, None)
        assert "mindy@wri.org" not in questions["authors"]["instructions"]
        assert "[REDACTED]" in questions["authors"]["instructions"]


class TestParseAnswers:
    def _body(self, answers):
        return {"model": "typesafe/jev-1.14", "answers": answers}

    def test_reads_noul_probabilities(self):
        body = self._body({"title": {"type": "noul", "noul": 0.93, "confidence": 0.86},
                           "doi": {"type": "noul", "noul": 0.2}})
        assert parse_answers(body, ["title", "doi"]) == {"title": 0.93, "doi": 0.2}

    def test_missing_answer_is_an_error(self):
        with pytest.raises(JudgeError, match="no answer for doi"):
            parse_answers(self._body({"title": {"type": "noul", "noul": 0.9}}), ["title", "doi"])

    def test_refusal_is_an_error(self):
        with pytest.raises(JudgeError, match="refused title"):
            parse_answers(self._body({"title": {"type": "refusal"}}), ["title"])

    @pytest.mark.parametrize("answer", [
        {"type": "noul", "noul": 1.5},
        {"type": "noul", "noul": "0.9"},
        {"type": "noul", "noul": True},
        {"type": "choice", "choice": "yes"},
    ])
    def test_malformed_answer_is_an_error(self, answer):
        with pytest.raises(JudgeError, match="malformed answer for title"):
            parse_answers(self._body({"title": answer}), ["title"])

    def test_no_answers_object_is_an_error(self):
        with pytest.raises(JudgeError, match="no answers object"):
            parse_answers({"model": "x"}, ["title"])


class TestScore:
    def test_weakest_field_decides(self):
        assert doc_score({"title": 0.95, "authors": 0.41}) == 0.41
        assert weakest_field({"title": 0.95, "authors": 0.41}) == "authors"

    def test_nothing_asked_scores_one(self):
        assert doc_score({}) == 1.0
        assert weakest_field({}) is None

# --- transport -------------------------------------------------------------

class _Resp:
    def __init__(self, status, body=None, text_body=False):
        self.status_code = status
        self._body = body
        self._text_body = text_body

    def json(self):
        if self._text_body:
            raise ValueError("not json")
        return self._body


@pytest.fixture
def client_env(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setenv("JUDGE_MODEL", "typesafe/jev-1.14")
    from app.config import get_settings
    get_settings.cache_clear()
    monkeypatch.setattr("worker.judge_client.time.sleep", lambda s: None)
    yield
    get_settings.cache_clear()


def _patch_post(monkeypatch, responses):
    calls = []

    def post(url, headers, json, timeout):
        calls.append({"url": url, "headers": headers, "json": json})
        r = responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r
    monkeypatch.setattr("worker.judge_client.requests.post", post)
    return calls


_OK = {"model": "typesafe/jev-1.14", "answers": {"title": {"type": "noul", "noul": 0.9}}}


class TestJudgeClient:
    def test_posts_model_state_questions_and_returns_body(self, client_env, monkeypatch):
        from worker import judge_client
        calls = _patch_post(monkeypatch, [_Resp(200, _OK)])
        body = judge_client.ask({"document_text": "x"}, {"title": {"type": "noul"}})
        assert body == _OK
        assert calls[0]["url"] == "https://openrouter.ai/api/alpha/decisions"
        assert calls[0]["headers"]["Authorization"] == "Bearer test-key"
        assert calls[0]["json"] == {"model": "typesafe/jev-1.14",
                                    "state": {"document_text": "x"},
                                    "questions": {"title": {"type": "noul"}}}

    def test_model_override(self, client_env, monkeypatch):
        from worker import judge_client
        calls = _patch_post(monkeypatch, [_Resp(200, {**_OK, "model": "cloudflare/clef-flash"})])
        judge_client.ask({}, {}, model="cloudflare/clef-flash")
        assert calls[0]["json"]["model"] == "cloudflare/clef-flash"

    def test_dated_variant_of_the_pinned_model_is_accepted(self, client_env, monkeypatch):
        from worker import judge_client
        _patch_post(monkeypatch, [_Resp(200, {**_OK, "model": "typesafe/jev-1.14-20261014"})])
        assert judge_client.ask({}, {})["model"] == "typesafe/jev-1.14-20261014"

    def test_other_model_served_is_an_error(self, client_env, monkeypatch):
        from worker import judge_client
        from worker.judge import JudgeError
        _patch_post(monkeypatch, [_Resp(200, {**_OK, "model": "typesafe/jev-1.13"})])
        with pytest.raises(JudgeError, match="served"):
            judge_client.ask({}, {})

    def test_sibling_of_the_pinned_model_served_is_an_error(self, client_env, monkeypatch):
        from worker import judge_client
        from worker.judge import JudgeError
        _patch_post(monkeypatch, [_Resp(200, {**_OK, "model": "typesafe/jev-1.14-mini"})])
        with pytest.raises(JudgeError, match="served"):
            judge_client.ask({}, {})

    def test_403_is_fatal_without_retry(self, client_env, monkeypatch):
        from worker import judge_client
        from worker.judge import JudgeError
        calls = _patch_post(monkeypatch, [
            _Resp(403, {"error": {"code": 403, "message": "Workspace monthly budget exceeded"}})])
        with pytest.raises(JudgeError, match="HTTP 403: Workspace monthly budget exceeded"):
            judge_client.ask({}, {})
        assert len(calls) == 1

    def test_429_is_retried_once(self, client_env, monkeypatch):
        from worker import judge_client
        calls = _patch_post(monkeypatch, [_Resp(429, {}), _Resp(200, _OK)])
        assert judge_client.ask({}, {}) == _OK
        assert len(calls) == 2

    def test_two_retryable_failures_give_up(self, client_env, monkeypatch):
        import requests
        from worker import judge_client
        from worker.judge import JudgeError
        _patch_post(monkeypatch, [requests.ConnectionError("down"), _Resp(502, {})])
        with pytest.raises(JudgeError, match="HTTP 502"):
            judge_client.ask({}, {})

    def test_non_json_body_is_an_error(self, client_env, monkeypatch):
        from worker import judge_client
        from worker.judge import JudgeError
        _patch_post(monkeypatch, [_Resp(200, text_body=True)])
        with pytest.raises(JudgeError, match="non-JSON"):
            judge_client.ask({}, {})

    def test_missing_key_is_unavailable(self, monkeypatch):
        monkeypatch.setenv("OPENROUTER_API_KEY", "")
        from app.config import get_settings
        get_settings.cache_clear()
        from worker import judge_client
        from worker.judge import JudgeUnavailable
        with pytest.raises(JudgeUnavailable):
            judge_client.ask({}, {})
        get_settings.cache_clear()


class TestRedactPii:
    def test_hides_an_email(self):
        assert redact_pii("Contact: a.b@wri.org for details") == "Contact: [REDACTED] for details"

    def test_hides_an_ip_address(self):
        assert redact_pii("server 10.0.0.12 answered") == "server [REDACTED] answered"

    def test_hides_an_ssn_shaped_run(self):
        assert redact_pii("id 123-45-6789 on file") == "id [REDACTED] on file"

    @pytest.mark.parametrize("card", ["4111111111111111", "4111 1111 1111 1111", "4111-1111-1111-1111"])
    def test_hides_a_card_like_run(self, card):
        assert redact_pii(f"card {card} end") == "card [REDACTED] end"

    def test_keeps_metadata_the_judge_reads(self):
        text = ("Business Air Travel and Climate (2021). DOI 10.46830/wriwp.20.00148. "
                "Hernandez, Mindy; Xu, Shengyin. Pages 2019, 2020, 2021 are cited.")
        assert redact_pii(text) == text

    @pytest.mark.parametrize("phone", [
        "+44 (0)20 7910 9999", "+91 (11) 4056 2720", "+1 202-729-7777",
        "(202) 729-7777", "2025550123",
    ])
    def test_hides_a_phone_number(self, phone):
        assert redact_pii(f"call {phone} today") == "call [REDACTED] today"

    def test_keeps_years_ranges_and_dois(self):
        text = "2019-2020, pp. 2019 2020 2021, DOI 10.46830/wriwp.20.00148"
        assert redact_pii(text) == text

    def test_redacts_an_isbn_too(self):
        # Deliberate: the card pattern is deliberately broad because a missed
        # card-like run blocks the whole document, while an ISBN is not a judged field.
        assert redact_pii("ISBN 978-1-56973-923-5") == "ISBN [REDACTED]"

    @pytest.mark.parametrize("phone", ["202-729-7777", "1-202-729-7777", "202.729.7777", "1 202 729 7777"])
    def test_hides_a_north_american_number(self, phone):
        assert redact_pii(f"tel {phone}.") == "tel [REDACTED]."

    def test_keeps_a_year_range(self):
        assert redact_pii("published 2019-2020") == "published 2019-2020"

    def test_hides_a_sentence_final_phone_number(self):
        assert redact_pii("call 2025550123.") == "call [REDACTED]."
        assert redact_pii("call +44 20 7910 9999.") == "call [REDACTED]."

    def test_partially_redacts_a_multi_digit_country_prefix(self):
        # Deliberate: taking the prefix too needs a pattern loose enough to eat
        # page ranges, so the trailing groups match and "44" survives.
        assert redact_pii("44 207 910 9999") == "44 [REDACTED]"

    def test_redacts_a_dense_year_run_too(self):
        assert redact_pii("2019 2020 2021 2022") == "[REDACTED]"
