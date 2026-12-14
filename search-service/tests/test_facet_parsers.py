"""Deterministic facet parsers vs the labeled fixture set.

The fixture is the derivation artifact for parser behavior (spec §7): if a
pattern change breaks a trap case, the change is wrong, not the fixture."""
import json
from pathlib import Path

import pytest

from app.facet_parsers import parse_facets

_FIX = json.loads(
    (Path(__file__).parent / "fixtures" / "facet_queries.json").read_text()
)


@pytest.mark.parametrize(
    "case", _FIX["queries"], ids=[c["q"][:40] for c in _FIX["queries"]]
)
def test_labeled_facet_extraction(case):
    got = parse_facets(case["q"], today_year=_FIX["today_year"])
    got_pairs = sorted((f.facet, f.value) for f in got)
    want_pairs = sorted((f["facet"], f["value"]) for f in case["facets"])
    assert got_pairs == want_pairs


def test_parser_facets_are_hard_parser_sourced():
    for f in parse_facets("hydrogen since 2020 in spanish", today_year=2026):
        assert f.source == "parser"
        assert f.action == "hard"
        assert f.confidence == 0.9


def test_exclusion_clause_leaves_the_alias_residue():
    from app.facet_parsers import strip_exclusion_clauses

    residue = strip_exclusion_clauses(
        "urban finance – please exclude anything to do with electric buses?"
    )
    assert "electric buses" not in residue.lower()
    assert "urban finance" in residue.lower()

    # "exclude" as the clause's own verb is subject matter, not an instruction:
    # its words must survive for the alias expander.
    trap = "how can cities exclude cars from city centres"
    assert strip_exclusion_clauses(trap) == trap


def test_exclusion_term_stops_before_a_time_qualifier():
    """A trailing qualifier belongs to the query, not to the excluded phrase.

    Swallowing it would strip "since 2020" out of the search string, and the
    year filter is parsed from the query text independently — so the qualifier
    must survive both as a year facet and in the residue.
    """
    from app.facet_parsers import strip_exclusion_clauses

    q = "transport reports excluding aviation since 2020"
    pairs = sorted((f.facet, f.value) for f in parse_facets(q, today_year=2026))
    assert pairs == [("excluded_keyword", "aviation"), ("year_min", "2020")]
    residue = strip_exclusion_clauses(q)
    assert "since 2020" in residue
    assert "aviation" not in residue
