# search-service/tests/test_understanding.py
"""QueryUnderstanding schema + activation guard (design 2026-08-19 §4.1, §5).

Strict validation: a malformed object must be rejected WHOLE — half-applied
understanding is the brittleness the design bans."""
import pytest
from pydantic import ValidationError

from app.understanding import (
    Facet,
    QueryUnderstanding,
    Suggestion,
    understanding_active,
)


def test_defaults_are_empty_and_versioned():
    u = QueryUnderstanding()
    assert u.version == 1
    assert u.intent == "topical"
    assert u.facets == [] and u.variants == [] and u.suggestions == []
    assert u.degraded == []


def test_unknown_facet_name_rejected_whole():
    with pytest.raises(ValidationError):
        Facet(facet="vibe", value="good", confidence=0.9, source="parser", action="hard")


def test_out_of_range_confidence_rejected():
    with pytest.raises(ValidationError):
        Facet(facet="language", value="es", confidence=1.7, source="parser", action="hard")


def test_unknown_suggestion_type_rejected():
    with pytest.raises(ValidationError):
        Suggestion(type="telepathy", text="x")


def test_activation_guard():
    class S:  # duck-typed settings/request
        query_understanding_enabled = True

    class R:
        expansion = True

    assert understanding_active(S(), R()) is True
    R.expansion = False
    assert understanding_active(S(), R()) is False
    R.expansion = True
    S.query_understanding_enabled = False
    assert understanding_active(S(), R()) is False


def test_flag_defaults_off():
    from app.config import Settings
    assert Settings.model_fields["query_understanding_enabled"].default is False
    assert Settings.model_fields["query_understanding_llm_enabled"].default is False


def test_alias_expansions_default_empty_and_lookup_not_run():
    import app.alias_expand as ae

    def _boom():
        raise AssertionError("alias lookup must not run when expansion_lanes is off")

    orig = ae.db_expander
    ae.db_expander = _boom
    try:
        from app.understanding import build_understanding
        u = build_understanding("urban finance", explicit_facets=None, today_year=2026)
        assert u.alias_expansions == []
        assert "alias_expansion" not in u.degraded
    finally:
        ae.db_expander = orig


def test_alias_expansions_populated_when_lanes_on(monkeypatch):
    import app.alias_expand as ae
    from app.understanding import build_understanding

    class _Stub:
        def expand(self, query):
            return ["mass transit", "BRT"]

    monkeypatch.setattr(ae, "db_expander", lambda: _Stub())
    u = build_understanding(
        "bus systems", explicit_facets=None, today_year=2026, expansion_lanes=True
    )
    assert u.alias_expansions == ["mass transit", "BRT"]
    assert "alias_expansion" not in u.degraded


def test_alias_lookup_failure_soft(monkeypatch):
    import app.alias_expand as ae
    from app.understanding import build_understanding

    def _raise():
        raise RuntimeError("db down")

    monkeypatch.setattr(ae, "db_expander", _raise)
    u = build_understanding(
        "bus systems", explicit_facets=None, today_year=2026, expansion_lanes=True
    )
    assert u.alias_expansions == []
    assert "alias_expansion" in u.degraded


def test_topic_tags_empty_when_lanes_off():
    from app.understanding import build_understanding
    u = build_understanding("urban finance", explicit_facets=None, today_year=2026)
    assert u.topic_tags == []


def test_topic_tags_populated_when_lanes_on(monkeypatch):
    import app.topic_sense as ts
    from app.understanding import build_understanding

    class _Embed:
        def get_query_embedding(self, query):
            return [0.1] * 1536

    # P2.6: build_understanding calls nearby_tags(emb, facet); topic is the
    # default expansion_facet, so the topic key is populated.
    monkeypatch.setattr(ts, "nearby_tags", lambda emb, facet: [("Climate Resilience", 0.92)] if facet == "topic" else [])
    u = build_understanding(
        "heat resilience", explicit_facets=None, today_year=2026,
        expansion_lanes=True, embed_model=_Embed(),
    )
    assert u.topic_tags == [("Climate Resilience", 0.92)]
    assert u.matched_tags["topic"] == [("Climate Resilience", 0.92)]
    assert "matched_tags:topic" not in u.degraded


def test_topic_tags_empty_when_embed_model_none():
    from app.understanding import build_understanding
    u = build_understanding(
        "heat resilience", explicit_facets=None, today_year=2026,
        expansion_lanes=True, embed_model=None,
    )
    assert u.topic_tags == []
    assert "topic_tags" not in u.degraded


def test_topic_sense_failure_soft(monkeypatch):
    import app.topic_sense as ts
    from app.understanding import build_understanding

    class _Embed:
        def get_query_embedding(self, query):
            return [0.1] * 1536

    def _raise(emb, facet):
        raise RuntimeError("topic_sense db down")

    monkeypatch.setattr(ts, "nearby_tags", _raise)
    u = build_understanding(
        "heat resilience", explicit_facets=None, today_year=2026,
        expansion_lanes=True, embed_model=_Embed(),
    )
    assert u.topic_tags == []
    assert "matched_tags:topic" in u.degraded


def test_matched_tags_populated_per_facet(monkeypatch):
    """When expansion_facets includes geography, both facets are populated."""
    import app.topic_sense as ts
    from app.understanding import build_understanding

    class _Embed:
        def get_query_embedding(self, query):
            return [0.1] * 1536

    def _stub(emb, facet):
        if facet == "topic":
            return [("Climate Resilience", 0.92)]
        if facet == "geography":
            return [("Kenya", 0.88)]
        return []

    monkeypatch.setattr(ts, "nearby_tags", _stub)
    monkeypatch.setattr(ts, "literal_tags", lambda query, facet: [])
    from app.config import Settings
    monkeypatch.setattr("app.config.get_settings",
                        lambda: Settings(expansion_facets=["topic", "geography"]))
    u = build_understanding(
        "heat resilience in Kenya", explicit_facets=None, today_year=2026,
        expansion_lanes=True, embed_model=_Embed(),
    )
    assert u.matched_tags["topic"] == [("Climate Resilience", 0.92)]
    assert u.matched_tags["geography"] == [("Kenya", 0.88)]
    assert u.topic_tags == [("Climate Resilience", 0.92)]  # alias still works


def test_literal_geography_matched_without_any_embedding(monkeypatch):
    """A country the query spells out is matched even when the embedding lane
    never runs. This is the exact case the cosine floor dropped: "electric buses
    in India" missed India entirely while "India transport" found it at 0.40."""
    import app.topic_sense as ts
    from app.understanding import build_understanding

    monkeypatch.setattr(ts, "_facet_values", lambda facet: ("India", "Kenya"))
    from app.config import Settings
    monkeypatch.setattr("app.config.get_settings",
                        lambda: Settings(expansion_facets=["topic", "geography"]))
    u = build_understanding(
        "electric buses in India", explicit_facets=None, today_year=2026,
        expansion_lanes=True, embed_model=None,
    )
    assert u.matched_tags["geography"] == [("India", 1.0)]
    assert "matched_tags:geography" not in u.degraded


def test_literal_geography_outranks_the_cosine_match(monkeypatch):
    """A name in the query is certain; a diluted cosine for the same name must
    not displace it (or duplicate it)."""
    import app.topic_sense as ts
    from app.understanding import build_understanding

    class _Embed:
        def get_query_embedding(self, query):
            return [0.1] * 1536

    monkeypatch.setattr(ts, "_facet_values", lambda facet: ("India", "Kenya"))
    monkeypatch.setattr(
        ts, "nearby_tags",
        lambda emb, facet: [("Kenya", 0.34)] if facet == "geography" else [])
    from app.config import Settings
    monkeypatch.setattr("app.config.get_settings",
                        lambda: Settings(expansion_facets=["topic", "geography"]))
    u = build_understanding(
        "electric buses in India and Kenya", explicit_facets=None, today_year=2026,
        expansion_lanes=True, embed_model=_Embed(),
    )
    assert u.matched_tags["geography"] == [("India", 1.0), ("Kenya", 1.0)]


def test_matched_tags_default_topic_only(monkeypatch):
    """Default expansion_facets=['topic'] → only topic key (P2.5 byte-identical)."""
    import app.topic_sense as ts
    from app.understanding import build_understanding

    class _Embed:
        def get_query_embedding(self, query):
            return [0.1] * 1536

    seen_facets = []
    monkeypatch.setattr(ts, "nearby_tags", lambda emb, facet: seen_facets.append(facet) or [])
    u = build_understanding(
        "heat resilience", explicit_facets=None, today_year=2026,
        expansion_lanes=True, embed_model=_Embed(),
    )
    assert seen_facets == ["topic"]  # geography NOT queried under default config
    assert "geography" not in u.matched_tags


def test_matched_tags_empty_when_lanes_off():
    from app.understanding import build_understanding
    u = build_understanding("urban finance", explicit_facets=None, today_year=2026)
    assert u.matched_tags == {}
    assert u.topic_tags == []


def test_excluded_words_never_reach_the_alias_expander(monkeypatch):
    import app.alias_expand as ae
    from app.understanding import build_understanding

    seen = []

    class _Stub:
        def expand(self, query):
            seen.append(query)
            return ["transit financing"]

    monkeypatch.setattr(ae, "db_expander", lambda: _Stub())
    u = build_understanding(
        "urban finance – please exclude anything to do with electric buses?",
        explicit_facets=None,
        today_year=2026,
        expansion_lanes=True,
    )
    assert "electric buses" not in seen[0].lower()
    assert "urban finance" in seen[0].lower()
    assert [(f.facet, f.value) for f in u.facets] == [
        ("excluded_keyword", "electric buses")
    ]
