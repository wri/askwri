"""Metadata judge: what to ask a System One model about a document's extracted
metadata, how to read its answers, and how to reduce them to one score.

Pure functions. Transport: worker/judge_client.py. DB side and the pipeline
stage: worker/stages/judge.py. Design:
docs/superpowers/specs/2026-12-08-metadata-judge-autopromote-design.md

One Noul per judged field (JUDGE_FIELDS), phrased so a high probability means
"this value is right". The document's score is the WEAKEST field's probability:
one doubtful field keeps the document in review, and the verdict names that field.
"""
import re

# The fields the extractor writes (parse.py _EXTRACT_FIELDS), in that order.
FIELDS = ["title", "title_en", "authors", "doi", "year_published",
          "article_type", "wri_primary_office"]

# The fields the judge asks about. The rest are recorded as not judged: they are
# classifications the model cannot verify from 12k characters (office ~78% accurate
# in the October System One research), and they are what the spot-check list is for.
JUDGE_FIELDS = ["title", "title_en", "authors", "doi"]
NOT_JUDGED = [f for f in FIELDS if f not in JUDGE_FIELDS]

# Provenance the judge never second-guesses: a person or WRI's catalog set it.
TRUSTED_SOURCES = {"human", "external"}

# OpenRouter's Sensitive Info Guardrail blocks (403) any request whose state carries
# an email, phone, card-like digit run or IP address. None of those spans matter to a
# metadata verdict, so they are replaced before the call.
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_IP_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
# 13-19 digits, with optional single spaces/hyphens: card numbers, and long ids.
# Broad on purpose: a missed card-like run blocks the whole document (403, no
# verdict), while eating an ISBN or an id costs context only.
_CARD_RE = re.compile(r"\b\d(?:[ -]?\d){12,18}\b")
# Phone numbers, three shapes the guardrail flags: an international/parenthesised
# number with separators (an optional single-digit trunk group, "+44 (0)20 …",
# is part of it), a bare run of 10-13 digits, and North-American 3-3-4 with an
# optional leading country digit. A multi-digit country prefix is not part of a
# match, so "44 207 910 9999" is redacted in part and "44" survives: taking the
# prefix too needs a pattern loose enough to eat page ranges. Trailing
# punctuation is allowed, because a number in prose usually ends a sentence.
_PHONE_RE = re.compile(
    r"(?<![\d.])(?:\+\d{1,3}[ .-]?(?:\(\d{1,4}\)[ .-]?)?|\(\d{2,4}\)[ .-]?)"
    r"\d{2,4}(?:[ .-]?\d{2,4}){1,3}(?!\d)"
    r"|(?<![\d.])\d{10,13}(?!\d)"
    r"|(?<![\d.])(?:1[ .-])?\d{3}[ .-]\d{3}[ .-]\d{4}(?!\d)"
)


def redact_pii(text: str) -> str:
    """Replace the spans the guardrail blocks. What the judge reads survives: a
    DOI's periods, author lists, bibliography lines, single years and short page
    ranges. A dense run of 13+ digits — including consecutive years such as
    "2019 2020 2021 2022" — is redacted on purpose, because a missed card-like
    run costs the whole document while a year costs context only."""
    for pattern in (_EMAIL_RE, _IP_RE, _SSN_RE, _CARD_RE, _PHONE_RE):
        text = pattern.sub("[REDACTED]", text)
    return text


class JudgeError(RuntimeError):
    """No verdict: the call failed or the answer was unusable. Recorded."""


class JudgeUnavailable(JudgeError):
    """The judge is not configured here (no key). Not recorded as a judgment."""


_PRESENT = {
    "title": "Is `{v}` the title of the document in `document_text`, as printed "
             "on it? A subtitle joined after a colon counts as part of the title.",
    "title_en": "Is `{v}` the English title of the document in `document_text`: "
                "its own English title if it prints one, otherwise an accurate "
                "English translation of its title?",
    "authors": "Is `{v}` the complete author list of the document in "
               "`document_text`: the people and organizations credited as its "
               "authors, separated by semicolons?",
    "doi": "Is `{v}` the DOI of the document in `document_text` itself, not the "
           "DOI of a work it cites?",
    "year_published": "Is {v} the year the document in `document_text` was "
                      "published, not a year of its data, events, or cited works?",
    "article_type": "Is `{v}` an accurate publication type for the document in "
                    "`document_text`? Types are labels such as Working Paper, "
                    "Report, Article, Technical Note, Practice Note.",
    "wri_primary_office": "Is `{v}` the WRI geographic office primarily "
                          "responsible for the document in `document_text`? {vocab}",
}
_ABSENT = {
    "title": "Does the document in `document_text` print no title at all?",
    "title_en": "Does the document in `document_text` print no title at all?",
    "authors": "Does the document in `document_text` credit no authors at all?",
    "doi": "Does the document in `document_text` state no DOI for itself?",
    "year_published": "Does the document in `document_text` give no way to tell "
                      "the year it was published?",
    "article_type": "Does the document in `document_text` give no indication of "
                    "its publication type?",
    "wri_primary_office": "Does the document in `document_text` give no basis to "
                          "assign it a WRI geographic office? {vocab}",
}
_PRESENT_CRITERIA = {
    "true": "The value is correct for this document.",
    "false": "The value is wrong, incomplete, or belongs to something else.",
}
_ABSENT_CRITERIA = {
    "true": "Correct: the document does not state it.",
    "false": "Wrong: the document does state it.",
}


def _is_empty(value) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def build_questions(values: dict, provenance: dict | None,
                    office_vocab: set[str] | None) -> tuple[dict, dict]:
    """Return (questions keyed by field, {skipped field: its provenance})."""
    vocab = ("WRI's offices are: " + "; ".join(sorted(office_vocab)) + ".") if office_vocab else ""
    questions, skipped = {}, {}
    for f in FIELDS:
        if f in NOT_JUDGED:
            skipped[f] = "not judged"
            continue
        source = (provenance or {}).get(f)
        if source in TRUSTED_SOURCES:
            skipped[f] = source
            continue
        value = values.get(f)
        if _is_empty(value):
            text, criteria = _ABSENT[f].format(vocab=vocab), _ABSENT_CRITERIA
        else:
            text = _PRESENT[f].format(v=redact_pii(str(value).strip()), vocab=vocab)
            criteria = _PRESENT_CRITERIA
        questions[f] = {"type": "noul", "instructions": text.strip(), "criteria": criteria}
    return questions, skipped


def parse_answers(body, asked: list[str]) -> dict[str, float]:
    """Field -> P(value correct). Raises JudgeError on anything unexpected."""
    answers = body.get("answers") if isinstance(body, dict) else None
    if not isinstance(answers, dict):
        raise JudgeError("response has no answers object")
    out = {}
    for f in asked:
        answer = answers.get(f)
        if not isinstance(answer, dict):
            raise JudgeError(f"no answer for {f}")
        if answer.get("type") == "refusal":
            raise JudgeError(f"model refused {f}")
        p = answer.get("noul")
        if (answer.get("type") != "noul" or isinstance(p, bool)
                or not isinstance(p, (int, float)) or not 0.0 <= p <= 1.0):
            raise JudgeError(f"malformed answer for {f}: {answer!r}"[:200])
        out[f] = float(p)
    return out


def doc_score(ps: dict[str, float]) -> float:
    """The weakest field decides. Nothing asked (every field trusted) scores 1.0."""
    return min(ps.values()) if ps else 1.0


def weakest_field(ps: dict[str, float]) -> str | None:
    return min(ps, key=ps.get) if ps else None
