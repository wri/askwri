"""Confine parse's wri_primary_office to the office tag vocabulary.

Migration 1795105785000 exists because the parse stage wrote 'WRI Mexico' on 3
documents while the CSV carried 'WRI México' on 12, and the document editor's
dropdown is a SELECT DISTINCT over that column — so one LLM spelling became a
second "office" in the UI. The office facet is the option vocabulary; the writer
must not mint values outside it.
"""
from worker.stages.parse import _canonical_office, _extract_metadata_llm


def test_maps_case_accent_and_spacing_variants_onto_the_tag_spelling():
    vocab = {"WRI Mexico", "WRI India"}
    assert _canonical_office("wri méxico", vocab) == "WRI Mexico"
    assert _canonical_office("  WRI   India ", vocab) == "WRI India"


def test_drops_an_office_the_vocabulary_does_not_contain():
    assert _canonical_office("WRI Europe", {"WRI India"}) is None


def test_passes_the_value_through_when_there_are_no_office_tags_yet():
    # A fresh database has no office tags; dropping every extracted office there
    # would silently lose metadata instead of enforcing a vocabulary.
    assert _canonical_office("WRI Europe", set()) == "WRI Europe"


def test_drops_blank_values():
    assert _canonical_office(None, {"WRI India"}) is None
    assert _canonical_office("   ", {"WRI India"}) is None


def test_extraction_prompt_lists_the_allowed_offices(monkeypatch):
    """The enum lives in the prompt too, so the model picks a known spelling
    instead of producing a variant the write path then has to null out."""
    captured = {}

    def fake(system, user, schema, model, max_tokens=1500):
        captured["system"] = system
        return {f: None for f in schema["properties"]}

    monkeypatch.setattr("worker.llm.chat_json", fake)
    _extract_metadata_llm(
        "some text", "test-model", office_vocab={"WRI Europe", "WRI India"}
    )
    system = captured["system"]
    assert "WRI Europe" in system and "WRI India" in system
