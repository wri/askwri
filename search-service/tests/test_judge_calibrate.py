"""Calibration: label reconstruction, curve, recommendation, report, resume."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from worker.judge import JudgeUnavailable, build_questions
from worker.judge_calibrate import (AuditRow, _done_keys, _judge, curve, field_reliability,
                                    judged_wrong, recommend, reconstruct, report)

T0 = datetime(2026, 12, 1, tzinfo=timezone.utc)


def _at(minutes):
    return T0 + timedelta(minutes=minutes)


def _extract(minutes, **after):
    return AuditRow("system", "update", _at(minutes), {k: None for k in after}, after)


def _edit(minutes, before, after):
    return AuditRow("human", "update", _at(minutes), before, after)


def _promote(minutes):
    return AuditRow("human", "lifecycle", _at(minutes),
                    {"status": "needs_review"}, {"status": "searchable"})


CURRENT = {"title": "T", "title_en": "T", "authors": "Hernandez, Mindy", "doi": None,
           "year_published": 2021, "article_type": "Working Paper", "wri_primary_office": "WRI Global"}


class TestReconstruct:
    def test_never_promoted_is_not_a_case(self):
        assert reconstruct(CURRENT, {}, [_extract(0, title="T")]) is None

    def test_untouched_llm_field_is_right(self):
        case = reconstruct(CURRENT, {"authors": "llm"},
                           [_extract(0, authors="Hernandez, Mindy"), _promote(10)])
        assert case["values"]["authors"] == "Hernandez, Mindy"
        assert case["wrong"]["authors"] is False

    def test_human_correction_before_promotion_is_wrong(self):
        case = reconstruct(CURRENT, {"authors": "human"}, [
            _extract(0, authors="Hernandez, M."),
            _edit(5, {"authors": "Hernandez, M."}, {"authors": "Hernandez, Mindy"}),
            _promote(10)])
        assert case["values"]["authors"] == "Hernandez, M."
        assert case["wrong"]["authors"] is True

    def test_camel_case_keys_map_to_columns(self):
        case = reconstruct(CURRENT, {"year_published": "human"}, [
            _extract(0, year_published=2020),
            _edit(5, {"yearPublished": 2020}, {"yearPublished": 2021}),
            _promote(10)])
        assert case["values"]["year_published"] == 2020
        assert case["wrong"]["year_published"] is True

    def test_empty_field_a_human_filled_is_wrong(self):
        case = reconstruct({**CURRENT, "doi": "10.1/x"}, {"doi": "human"}, [
            _edit(5, {"doi": None}, {"doi": "10.1/x"}), _promote(10)])
        assert case["values"]["doi"] is None
        assert case["wrong"]["doi"] is True

    def test_edit_to_the_same_value_is_not_wrong(self):
        case = reconstruct(CURRENT, {"title": "human"}, [
            _extract(0, title="T"), _edit(5, {"title": "T "}, {"title": "T"}), _promote(10)])
        assert case["wrong"]["title"] is False

    def test_edit_after_promotion_does_not_count(self):
        case = reconstruct(CURRENT, {"authors": "human"}, [
            _extract(0, authors="Hernandez, M."), _promote(10),
            _edit(20, {"authors": "Hernandez, M."}, {"authors": "Hernandez, Mindy"})])
        assert case["values"]["authors"] == "Hernandez, M."
        assert case["wrong"]["authors"] is False

    def test_external_fields_are_excluded(self):
        case = reconstruct(CURRENT, {"doi": "external"}, [_promote(10)])
        assert "doi" not in case["values"] and "doi" not in case["wrong"]


class TestJudgedLabels:
    def test_a_correction_to_an_unjudged_field_is_not_a_judge_error(self):
        case = reconstruct(CURRENT, {}, [
            _extract(0, article_type="Working Paper"),
            _edit(5, {"articleType": "Working Paper"}, {"articleType": "Report"}),
            _promote(10)])
        assert case["wrong"]["article_type"] is True, "reconstruct labels all seven"
        questions, _ = build_questions(case["values"], {}, None)
        wrong = judged_wrong(case["wrong"], questions)
        assert "article_type" not in wrong and wrong["title"] is False
        assert not any(wrong.values())


class TestCurve:
    CASES = [{"score": 0.95, "wrong": False}, {"score": 0.9, "wrong": True},
             {"score": 0.8, "wrong": False}, {"score": 0.4, "wrong": True},
             {"score": None, "wrong": False}]

    def test_clearance_and_error_per_threshold(self):
        rows = {r["t"]: r for r in curve(self.CASES, [0.5, 0.85, 0.99])}
        assert rows[0.5] == {"t": 0.5, "cleared": 3, "clearance": 0.75, "errors": 1,
                             "error_rate": 1 / 3}
        assert rows[0.85]["cleared"] == 2 and rows[0.85]["error_rate"] == 0.5
        assert rows[0.99]["cleared"] == 0 and rows[0.99]["error_rate"] is None

    def test_recommend_lowest_threshold_within_budget(self):
        rows = [{"t": 0.6, "cleared": 50, "error_rate": 0.2},
                {"t": 0.7, "cleared": 40, "error_rate": 0.09},
                {"t": 0.8, "cleared": 30, "error_rate": 0.05}]
        assert recommend(rows, budget=0.10, min_cleared=20)["t"] == 0.7

    def test_recommend_needs_enough_cleared(self):
        rows = [{"t": 0.9, "cleared": 5, "error_rate": 0.0}]
        assert recommend(rows, budget=0.10, min_cleared=20) is None


class TestFieldReliability:
    def test_buckets_by_probability(self):
        lines = [{"ps": {"authors": 0.95}, "wrong": {"authors": False}},
                 {"ps": {"authors": 0.92}, "wrong": {"authors": True}},
                 {"ps": {"authors": 0.15}, "wrong": {"authors": True}}]
        rel = field_reliability(lines)
        assert rel["authors"]["0.9-1.0"] == {"n": 2, "wrong": 1}
        assert rel["authors"]["0.1-0.2"] == {"n": 1, "wrong": 1}


def _line(set_name, doc_id, ps, score, doc_wrong=False):
    """One collect output line, shaped like worker.judge_calibrate.collect's."""
    return {"set": set_name, "document_id": str(doc_id), "model": "m", "ps": ps,
            "score": score, "served": "m" if score is not None else None,
            "error": None if score is not None else "no verdict",
            "wrong": {}, "doc_wrong": doc_wrong}


class TestReport:
    def test_stop_rule_divides_by_the_whole_backlog(self, tmp_path):
        calibration = [_line("calibration", i, {"authors": 0.95}, 0.95) for i in range(20)]
        backlog = ([_line("backlog", 100 + i, {"authors": 0.95}, 0.95) for i in range(2)]
                   + [_line("backlog", 200 + i, {}, None) for i in range(6)])
        jsonl = tmp_path / "collect.jsonl"
        jsonl.write_text("".join(json.dumps(line) + "\n" for line in calibration + backlog))
        forecast = report(jsonl, tmp_path / "cal")["models"]["m"]["forecast"]
        assert forecast["would_promote"] == 2
        assert forecast["backlog_judged"] == 2
        assert forecast["backlog_documents"] == 8
        assert forecast["clearance"] == 0.25

    def test_fragment_line_does_not_lose_the_report(self, tmp_path):
        calibration = [_line("calibration", i, {"authors": 0.95}, 0.95) for i in range(20)]
        jsonl = tmp_path / "collect.jsonl"
        jsonl.write_text("".join(json.dumps(line) + "\n" for line in calibration)
                         + '{"set": "calibration", "docu')
        model = report(jsonl, tmp_path / "cal")["models"]["m"]
        assert model["calibration_docs"] == 20
        assert model["recommended"] is not None


class TestResume:
    def test_partial_trailing_line_is_skipped(self, tmp_path):
        out = tmp_path / "collect.jsonl"
        out.write_text(json.dumps(_line("backlog", 1, {}, 1.0)) + "\n" + '{"set": "backlog", "docu')
        assert _done_keys(out) == {("backlog", "1", "m")}

    def test_missing_key_aborts_instead_of_recording(self, monkeypatch):
        from worker import judge_client

        def boom(*args, **kwargs):
            raise JudgeUnavailable("OPENROUTER_API_KEY not set")

        monkeypatch.setattr(judge_client, "ask", boom)
        with pytest.raises(JudgeUnavailable):
            _judge({}, {"authors": {}}, "m")
