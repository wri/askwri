# search-service/app/understanding.py
"""Query understanding — one schema-validated object per query.

Design: docs/plans/2026-08-19-query-expansion-design.md §4.1, §5.
P1 = deterministic tier only. Strict enums + confidence bounds: an invalid
object is rejected WHOLE (never half-applied). Every signal is one attempt,
failure-soft, recorded in `degraded`.
"""
from typing import Literal

from pydantic import BaseModel, Field, computed_field

UNDERSTANDING_VERSION = 1

# Facets whose vocabulary is mostly proper nouns, and therefore safe to match
# literally in the query text. A country or continent the query spells out is
# certain, and a substring check is exact, so it must not depend on a whole
# query embedding clearing a cosine floor. Topic labels are excluded on purpose:
# the embedding match already covers a verbatim mention, and a generic label
# ("transportation") appearing in the query would over-add a lane.
_LITERAL_FACETS = ("geography",)

# Policy mode for every facet type: "filter" facets exclude on metadata
# mismatch; "negate" facets exclude on content match. apply_facet_filters
# skips (logs) any facet type missing from this table.
FACET_MODES: dict[str, str] = {
    "year_min": "filter", "year_max": "filter",
    "date_min": "filter", "date_max": "filter",
    "language": "filter", "office": "filter", "program": "filter",
    "excluded_keyword": "negate",
}


class Facet(BaseModel):
    facet: Literal["year_min", "year_max", "date_min", "date_max", "language", "program", "office", "excluded_keyword"]
    value: str
    confidence: float = Field(ge=0.0, le=1.0)
    source: Literal["parser", "llm", "user"]
    action: Literal["hard", "soft", "suggest"]


class Suggestion(BaseModel):
    type: Literal["spelling", "disambiguation", "nearby_topic"]
    text: str


class QueryUnderstanding(BaseModel):
    version: int = UNDERSTANDING_VERSION
    intent: Literal["topical", "known_item", "catalog", "binary_presence"] = "topical"
    facets: list[Facet] = Field(default_factory=list)
    variants: list[str] = Field(default_factory=list)
    alias_expansions: list[str] = Field(default_factory=list)
    # P2.6: matched_tags keyed by facet, scales to N facets (replaces topic_tags).
    # Flag-off byte-identical (empty dict).
    matched_tags: dict[str, list[tuple[str, float]]] = Field(default_factory=dict)
    suggestions: list[Suggestion] = Field(default_factory=list)
    # Slice 6 (#356): the query's core noun phrase, for a corpus-coverage
    # abstain check. None when not extracted (LLM off/degraded). Flag-off
    # byte-identical (None).
    core_topic: str | None = None
    timings: dict = Field(default_factory=dict)
    degraded: list[str] = Field(default_factory=list)

    @computed_field  # backward-compat: topic_tags = matched_tags['topic']
    @property
    def topic_tags(self) -> list[tuple[str, float]]:
        return self.matched_tags.get("topic", [])


def understanding_active(settings, request) -> bool:
    """THE flag-off guard. All query-path understanding code must sit behind
    this returning True — that is what makes flag-off byte-identical."""
    return bool(
        getattr(settings, "query_understanding_enabled", False)
        and getattr(request, "expansion", True)
    )


def lanes_active(settings, request) -> bool:
    """THE P2 flag-off guard (design §4.3). Requires the P1 flag too: lanes
    consume the deterministic tier (alias lookup) and record degradation in
    the understanding object."""
    return understanding_active(settings, request) and bool(
        getattr(settings, "query_expansion_lanes_enabled", False)
    )


def user_facets(specs) -> list[Facet]:
    """Explicit chip state as hard user facets. An invalid chip is dropped,
    never fatal — shared by build_understanding and the flag-off /query path."""
    out: list[Facet] = []
    for spec in specs or []:
        try:
            out.append(Facet(facet=spec.facet, value=spec.value,
                             confidence=1.0, source="user", action="hard"))
        except Exception:  # noqa: BLE001 — invalid chip dropped, not fatal
            continue
    return out


def build_understanding(
    query: str, explicit_facets, today_year: int, expansion_lanes: bool = False,
    embed_model=None,
) -> QueryUnderstanding:
    """Deterministic tier (P1). Each signal isolated + failure-soft (spec §5).

    Explicit facets present ⇒ the user touched the chips: auto-detection is
    OFF for facets (spec §3 — the system stops second-guessing). Spelling
    suggestions still run. Topic sensing is attached separately after stage 1
    (topic_sense.attach_topic_suggestions) so the embed cache is warm.
    """
    u = QueryUnderstanding()

    if explicit_facets is not None:
        u.facets.extend(user_facets(explicit_facets))
        if len(u.facets) < len(explicit_facets):
            u.degraded.append("explicit_facets")
    else:
        try:
            from app import facet_parsers
            u.facets.extend(facet_parsers.parse_facets(query, today_year))
        except Exception:  # noqa: BLE001
            u.degraded.append("facet_parsers")

    try:
        from app.spell_suggest import db_suggester
        s = db_suggester().suggest(query)
        if s is not None:
            u.suggestions.append(s)
    except Exception:  # noqa: BLE001
        u.degraded.append("spell_suggest")

    if expansion_lanes:
        # P2 alias lane source (design §4.3). One attempt, failure-soft:
        # no expansions means no extra lane — degrade toward P1 behavior.
        try:
            from app.alias_expand import db_expander
            from app.facet_parsers import strip_exclusion_clauses
            # The excluded words must never become related search terms.
            u.alias_expansions = db_expander().expand(strip_exclusion_clauses(query))
        except Exception:  # noqa: BLE001
            u.degraded.append("alias_expansion")

        # P2.6 matched_tags — semantic query→tag match per facet (design §4.1),
        # plus a deterministic literal pass: a country or name the query
        # spells out is certain, so it must not depend on the embedding lane or
        # its cosine floor. Literal matches are set first and the semantic pass
        # merges behind them (topic_sense.merge_matched), so the embed call
        # failing now costs the semantic matches only. One attempt per facet,
        # failure-soft (spec §5): a failing facet degrades to [] for that facet
        # alone.
        try:
            from app import topic_sense
            from app.config import get_settings
            s = get_settings()
            for facet in s.expansion_facets:
                if facet not in _LITERAL_FACETS:
                    continue
                try:
                    u.matched_tags[facet] = topic_sense.literal_tags(query, facet)
                except Exception:  # noqa: BLE001
                    u.degraded.append(f"matched_tags:{facet}")

            # The query embedding is an LRU hit after stage 1 in the real path;
            # tests stub embed_model. No embed_model ⇒ literal matches only.
            if embed_model is not None:
                emb = embed_model.get_query_embedding(query)
                for facet in s.expansion_facets:
                    try:
                        semantic = topic_sense.nearby_tags(emb, facet)
                    except Exception:  # noqa: BLE001
                        u.degraded.append(f"matched_tags:{facet}")
                        continue
                    u.matched_tags[facet] = topic_sense.merge_matched(
                        u.matched_tags.get(facet, []), semantic,
                        s.topic_sense_top_k)
        except Exception:  # noqa: BLE001 — feature import, settings or embed failed
            u.degraded.append("matched_tags")

    return u
