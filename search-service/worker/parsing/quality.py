"""Numbers kept against the page's own text layer (spec 4.3, flag-only).

Ported from evaluation/parser-eval/score_text_layer.py: the same number regex,
character fold and multiset recall, and the exclusions that apply to a single
output (fewer than MIN_REF_NUMBERS reference numbers; a damaged text layer).
The evaluation's third exclusion, 'suspect' pages, compares several
candidates; there is only one here. That is safe only because the score never
triggers a retry or a failure: it records `quality` and a `low_quality` flag.
Before a retry is ever tied to it, measure the trigger rate on the corpus.
"""
import collections
import re

NUM = re.compile(r"(?<![A-Za-z0-9_.,])[-+−]?\d+(?:[.,]\d+)*")
BAD = re.compile("[�-]")
FOLD = str.maketrans({**{c: str(i) for i, c in enumerate("⁰¹²³⁴⁵⁶⁷⁸⁹")},
                      **{c: str(i) for i, c in enumerate("₀₁₂₃₄₅₆₇₈₉")},
                      **{chr(0xFF10 + i): str(i) for i in range(10)},
                      "ﬀ": "ff", "ﬁ": "fi", "ﬂ": "fl", "ﬃ": "ffi", "ﬄ": "ffl"})
MIN_REF_NUMBERS = 5


def _nums(text: str) -> collections.Counter:
    return collections.Counter(n.replace("−", "-").replace(",", ".").lstrip("+")
                               for n in NUM.findall(text.translate(FOLD)))


def _strip_html(text: str) -> str:
    text = re.sub(r"<(td|th)\b[^>]*>", " | ", text, flags=re.I)
    return re.sub(r"<[^>]+>", " ", text)


def score(output: str, layer: str) -> float | None:
    """Share of the layer's numbers present in the output, or None when the
    page cannot be scored."""
    if len(BAD.findall(layer)) >= 5:
        return None
    ref = _nums(layer)
    total = sum(ref.values())
    if total < MIN_REF_NUMBERS:
        return None
    out = _nums(_strip_html(output))
    return sum(min(v, out[k]) for k, v in ref.items()) / total
