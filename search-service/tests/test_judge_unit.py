"""Unit tests for the metadata judge's pure logic and its OpenRouter transport.
No database, no network."""
import pytest

from worker.judge import (
    FIELDS, JudgeError, build_questions, doc_score, parse_answers, weakest_field,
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
    def test_one_noul_per_field_with_value_in_instructions(self):
        questions, skipped = build_questions(_VALUES, {}, None)
        assert list(questions) == FIELDS
        assert skipped == {}
        for f, q in questions.items():
            assert q["type"] == "noul"
            assert set(q["criteria"]) == {"true", "false"}
        assert "Hernandez, Mindy; Xu, Shengyin" in questions["authors"]["instructions"]
        assert "2021" in questions["year_published"]["instructions"]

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
        assert skipped == {"authors": "human", "doi": "external"}

    def test_office_vocabulary_is_listed(self):
        questions, _ = build_questions(_VALUES, {}, {"WRI India", "WRI Global"})
        assert "WRI Global; WRI India" in questions["wri_primary_office"]["instructions"]

    def test_braces_in_a_value_are_not_format_fields(self):
        questions, _ = build_questions({**_VALUES, "title": "A {weird} title"}, {}, None)
        assert "A {weird} title" in questions["title"]["instructions"]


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
