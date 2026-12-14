"""Deterministic facet parsers — year ranges and language (design §4.1).

CONSERVATIVE BY CONSTRUCTION. This corpus is full of target years ("net zero
by 2050", "2030 targets") that are not publication-year constraints, and of
nationality adjectives ("spanish cities") that are not language constraints.
Every pattern here requires an explicit constraint word, and every matched
year must be <= today_year. The trap cases in
tests/fixtures/facet_queries.json are load-bearing: a pattern change that
breaks one is wrong.
"""
import re

from app.understanding import Facet

_Y = r"(19[5-9]\d|20\d\d)"

# Prose connectors ("to"/"and") require a constraint word — bare
# "2019 and 2021" in a sentence describes subject matter, not a publication
# window. The compact numeric forms "2021-2024"/"2021–2024" are themselves
# explicit range notation and fire bare.
_RANGE_RE = re.compile(
    rf"\b(?:(?:between|from)\s+{_Y}\s*(?:-|–|\bto\b|\band\b)\s*{_Y}"
    rf"|{_Y}\s*[-–]\s*{_Y})\b",
    re.I,
)
_SINCE_RE = re.compile(rf"\b(?:since|after)\s+{_Y}\b", re.I)
# Open-ended floor ("between 2023 and now", "2023 to now", "from 2023
# onward", "2021-present"). The range rule above needs two literal years, so
# these matched nothing and the only facet on offer was the LLM's suggest-tier
# one, which never renders as a chip and never filters. Same result as
# "since 2023": year_min alone, no ceiling.
_OPEN_MIN_RE = re.compile(
    rf"\b(?:(?:between|from)\s+)?{_Y}\s*(?:-|–|\bto\b|\band\b)\s*"
    rf"(?:now|present|today|date)\b"
    rf"|\b(?:from\s+)?{_Y}\s*(?:onward|onwards|and\s+later|or\s+later)\b",
    re.I,
)
_BEFORE_RE = re.compile(
    rf"\b(?:(?:before|until|up to|prior to|pre[-\s])\s*{_Y}"
    rf"|{_Y}\s+and\s+(?:earlier|before))\b",
    re.I,
)
# Bare floor: "reports from 2020", "post-2018 studies". "from" is a
# constraint word of the same family as since/after, which the design already
# accepts ("lessons from 2018 floods" is the accepted cost: one wrong year chip,
# removable in one click). The lookahead keeps range phrasings for the range
# rule above, so a rejected target window ("from 2023 to 2035") stays empty
# rather than collapsing to its floor.
_FLOOR_RE = re.compile(
    rf"\b(?:from\s+|post[-\s])\s*{_Y}\b"
    rf"(?!\s*(?:-|–|\bto\b|\band\b)\s*{_Y})",
    re.I,
)
_PUBLISHED_IN_RE = re.compile(rf"\bpublished\s+in\s+{_Y}\b", re.I)
_LAST_N_RE = re.compile(r"\b(?:last|past)\s+(\d{1,2})\s+years?\b", re.I)

_LANGUAGES = {
    "spanish": "es",
    "portuguese": "pt",
    "chinese": "zh",
    "mandarin": "zh",
    "english": "en",
    "indonesian": "id",
    "french": "fr",
    "russian": "ru",
    "hindi": "hi",
}
# Constraint phrasings only — a bare adjective ("spanish cities") never fires.
# "in <lang>" fires only if followed by a preposition (about/on/for/...),
# punctuation, or end-of-string — so "in chinese cities" (geography) does
# NOT fire, but "reports in chinese on freight" (language) does. The
# trailing-noun case is the d2 trap: "Chinese cities" read as language=zh
# silently filtered the EN golden docs pre-rerank.
_LANG_RE = re.compile(
    r"(?:\bin\s+(spanish|portuguese|chinese|mandarin|english|indonesian"
    r"|french|russian|hindi)\b"
    r"(?=\s+(?:about|on|for|regarding|concerning)\b|[^\w\s]|$)"
    r"|\b(spanish|portuguese|chinese|mandarin|english|indonesian"
    r"|french|russian|hindi)[-\s]language\b)",
    re.I,
)


# Exclusion instructions ("everything on X except Y"). "without"/"minus" are
# deliberately not parsed: they read identically in ordinary prose ("cities
# without public transport"), so a rule for them buys false filters more often
# than real ones. Decision recorded 2026-12-14.
# shortcut: "without X" / "minus X" exclusion wording is not honoured, upgrade
# when a false-positive audit of those two markers shows they earn their keep.
_EXCLUDE_FILLER = (
    r"(?:anything\s+(?:to\s+do\s+with|about|on|else\s+on|related\s+to|specific\s+to)\s+"
    r"|any\s+(?:papers?|docs?|documents?|work|research)\s+"
    r"|papers?\s+|docs?\s+|documents?\s+)?"
)
# The term ends at punctuation, at the end of the query, or before a time
# qualifier — "excluding aviation since 2020" excludes aviation, not the phrase
# "aviation since 2020", and stripping the qualifier out of the search string
# would silently drop "since 2020" from the query. Territory qualifiers ("in
# India") are left in: they are not separable from an entity name here.
_TEMPORAL_QUALIFIER = (
    rf"(?:since|after|before|until|from|between|during|in)\s+(?:the\s+)?"
    rf"(?:last\s+)?{_Y}\b|{_Y}\s*[-–]\s*{_Y}\b"
)
_EXCLUDE_TERM = rf"([^,.;:?!–—]+?)(?=\s+(?:{_TEMPORAL_QUALIFIER})|[,.;:?!–—]|$)"
# Subordinating forms read as instructions anywhere in the sentence.
_EXCLUDING_RE = re.compile(rf"\bexcluding\s+{_EXCLUDE_FILLER}{_EXCLUDE_TERM}", re.I)
# ExcluIR's annotators produced these cues too (AAAI 2025). "besides" is left
# out on purpose: it as often means "in addition to".
_CUE_PHRASE_RE = re.compile(
    rf"\b(?:other\s+than|aside\s+from|apart\s+from|not\s+including)\s+"
    rf"{_EXCLUDE_FILLER}{_EXCLUDE_TERM}",
    re.I,
)
_EXCEPT_RE = re.compile(
    rf"\bexcept(?:\s+for)?\s+{_EXCLUDE_FILLER}{_EXCLUDE_TERM}", re.I
)
# Bare "exclude" is usually the clause's own verb ("how can cities exclude
# cars"), so it counts only after a clause break or "please".
_EXCLUDE_IMPERATIVE_RE = re.compile(
    rf"(?:\bplease\s+|(?:^|[,;:–—])\s*(?:please\s+)?)exclude\s+"
    rf"{_EXCLUDE_FILLER}{_EXCLUDE_TERM}",
    re.I,
)
_EXCLUSION_RES = (_EXCLUDE_IMPERATIVE_RE, _EXCLUDING_RE, _CUE_PHRASE_RE, _EXCEPT_RE)


def _exclusion_facets(query: str) -> list[Facet]:
    out: list[Facet] = []
    for pattern in _EXCLUSION_RES:
        for m in pattern.finditer(query):
            term = " ".join(m.group(1).split())
            if term and not any(f.value == term for f in out):
                out.append(_facet("excluded_keyword", term))
    return out


def strip_exclusion_clauses(query: str) -> str:
    """The query without its exclusion instructions — what alias expansion reads.

    Left in, the excluded words come back as related search terms ("electric
    buses" → "e-buses", "electric transit"), so the query asks for the very
    thing the user excluded.
    """
    for pattern in _EXCLUSION_RES:
        query = pattern.sub(" ", query)
    return " ".join(query.split())


def _facet(name: str, value: str) -> Facet:
    return Facet(facet=name, value=value, confidence=0.9, source="parser", action="hard")


def parse_facets(query: str, today_year: int) -> list[Facet]:
    facets: list[Facet] = []
    remaining = query

    m = _RANGE_RE.search(remaining)
    if m:
        lo, hi = sorted(int(g) for g in m.groups() if g is not None)
        if hi <= today_year:
            facets.append(_facet("year_min", str(lo)))
            facets.append(_facet("year_max", str(hi)))
            remaining = remaining[: m.start()] + remaining[m.end():]

    if not any(f.facet == "year_min" for f in facets):
        m = _OPEN_MIN_RE.search(remaining)
        if m:
            year = int(next(g for g in m.groups() if g is not None))
            if year <= today_year:
                facets.append(_facet("year_min", str(year)))
                remaining = remaining[: m.start()] + remaining[m.end():]

    if not any(f.facet == "year_min" for f in facets):
        m = _SINCE_RE.search(remaining)
        if m and int(m.group(1)) <= today_year:
            facets.append(_facet("year_min", m.group(1)))
            remaining = remaining[: m.start()] + remaining[m.end():]
        else:
            m = _LAST_N_RE.search(remaining)
            if m:
                facets.append(_facet("year_min", str(today_year - int(m.group(1)))))
                remaining = remaining[: m.start()] + remaining[m.end():]

    if not any(f.facet == "year_min" for f in facets):
        m = _FLOOR_RE.search(remaining)
        if m and int(m.group(1)) <= today_year:
            facets.append(_facet("year_min", m.group(1)))
            remaining = remaining[: m.start()] + remaining[m.end():]

    if not any(f.facet == "year_max" for f in facets):
        m = _BEFORE_RE.search(remaining)
        year = int(next(g for g in m.groups() if g is not None)) if m else None
        if year is not None and year <= today_year:
            facets.append(_facet("year_max", str(year)))
            remaining = remaining[: m.start()] + remaining[m.end():]

    if not any(f.facet in ("year_min", "year_max") for f in facets):
        m = _PUBLISHED_IN_RE.search(remaining)
        if m and int(m.group(1)) <= today_year:
            facets.append(_facet("year_min", m.group(1)))
            facets.append(_facet("year_max", m.group(1)))

    m = _LANG_RE.search(query)
    if m:
        lang_word = (m.group(1) or m.group(2)).lower()
        facets.append(_facet("language", _LANGUAGES[lang_word]))

    facets.extend(_exclusion_facets(query))

    return facets
