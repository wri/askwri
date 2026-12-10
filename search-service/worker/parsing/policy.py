"""The parse policy: what a PDF page is turned into, and how that is asked for.

Two transports build their requests here: the worker through OpenRouter
(openrouter_body) and the one-time rebuild through the Anthropic Batch API
(anthropic_params). Same model, prompt, budget and effort either way, so a page
becomes the same kind of text whichever path parsed it.

POLICY_VERSION is stamped on every row the Sonnet parser writes
("<parse_model>+<POLICY_VERSION>"). Bump it whenever anything that changes
emitted text changes: the prompt, MAX_TOKENS, EFFORT, the routing pin, the page
split or blank rule (pages.py), the ladder constants (LENGTH_RETRY_*, IMAGE_*),
or normalize(). tests/test_parse_policy.py
pins a fingerprint of the constants per version, so an unbumped change to them
fails CI; logic changes in normalize()/pages.py are not fingerprinted, so bump
by hand. A bump does NOT re-parse stored text; that is always deliberate
(reingest_all --reparse). The version tells you which policy produced a row.
"""
import base64
import hashlib
import json
import re

from worker.parsing import pages

POLICY_VERSION = "p4"

# The 24 November 2026 evaluation's prompt, verbatim
# (evaluation/results/parser-comparison-2026-11-24/recovery-v2/run-settings.json).
BASE_PROMPT = (
    "Transcribe this single PDF page exhaustively and verbatim in its original "
    "language into Markdown. Preserve logical reading order, all headings, "
    "paragraphs, numbers, units, captions, footnotes, references, headers and "
    "footers. Represent tables with their row and column relationships. Do not "
    "summarize, translate, paraphrase, infer, or omit content. Include visible "
    "chart labels and values; do not invent values from geometry. Do not "
    "generate figure descriptions. Return only the transcription, without a "
    "code fence."
)

# Added for production; measured by the Task 11 gate. Pipe tables keep one table
# format corpus-wide and cost fewer output tokens than HTML. The grouping rule
# targets Sonnet's one evaluated defect: a four-column Portuguese figure
# returned as a flat list (80/96 reference cells).
FORMAT_RULES = (
    "Format rules:\n"
    "- Write every table as a Markdown pipe table with a header row. Never use "
    "HTML. When a cell spans several rows or columns, repeat its text in each "
    "cell it covers.\n"
    "- When a figure or list arranges items in labelled columns or groups, "
    "transcribe it as a table with those columns, not as a single list.\n"
    "- Transcribe every chart's legend, axis titles, axis tick values and axis "
    "labels as text, in reading order, even when the chart itself is drawn as "
    "an image.\n"
    "- Write nothing before or after the transcription.\n"
    "- If the page has no visible text, return nothing."
)

PROMPT = f"{BASE_PROMPT}\n\n{FORMAT_RULES}"

MAX_TOKENS = 24000   # the evaluation's output budget
EFFORT = "high"      # Sonnet 5.5's default, stated explicitly

# finish=length (spec 4.2 step 3): one retry at this budget, with this timeout,
# before the text-layer fallback. Only when settings.parse_length_retry is on.
LENGTH_RETRY_MAX_TOKENS = 64000
# With the 300 s first attempt one page can take ~21 min, past worker_reap_minutes
# (15, app/config.py): a second worker can reap the job while this page is in flight.
LENGTH_RETRY_TIMEOUT_S = 900.0

# Served by Anthropic's first-party endpoint or not at all: no other host, no
# fallback. `data_collection: "deny"` is deliberately ABSENT (p3, 2026-12-02):
# on the WRI OpenRouter account it excludes Anthropic outright, because deny
# requires a zero-retention route and Anthropic retains prompts by default. The
# request came back 404 "0 endpoints out of 1 requested are available ... ZDR
# violation". Zero data retention was never a requirement for this corpus
# (decision 2026-12-01: the material is published WRI work, Anthropic's own
# retention policy applies). Re-adding "deny" or "zdr": True is a policy bump
# and needs an account that supports it.
PROVIDER = {"only": ["anthropic"], "allow_fallbacks": False}

# A page whose text layer holds at least this many characters must not come
# back empty. Only EMPTY fails: a ratio rule would trip on invisible text layers
# (research §3: one page hides a 15,700-character spreadsheet).
EMPTY_OUTPUT_MIN_LAYER_CHARS = 200

# Requests are capped at 32 MB, and base64 inflates the bytes 1.37x.
MAX_PAGE_PDF_BYTES = 22 * 1024 * 1024

# Image path (spec 4.2 step 2). OpenRouter batch caps an image at 5 MiB
# decoded; the long edge is confirmed by probe 5.4.4.
IMAGE_LONG_EDGE_PX = 2000
IMAGE_MAX_BYTES = 5 * 1024 * 1024

_FENCE = re.compile(r"\A```[A-Za-z]*\n(.*)\n```\Z", re.S)
_HTML_TABLE = re.compile(r"<table\b", re.I)


def normalize(text: str | None) -> str:
    """Strip outer whitespace and one code fence wrapping the WHOLE reply."""
    text = (text or "").strip()
    m = _FENCE.match(text)
    return m.group(1).strip() if m else text


def has_html_table(text: str) -> bool:
    return bool(_HTML_TABLE.search(text))


def page_problem(text: str, finish: str, layer_chars: int) -> str | None:
    """Why this page's (normalized) output cannot be stored, or None.
    `finish` is mapped so 'stop' means completed; 'length' is truncation,
    'refusal' a safety decline."""
    if finish != "stop":
        return f"did not finish (finish={finish})"
    if not text and layer_chars >= EMPTY_OUTPUT_MIN_LAYER_CHARS:
        return f"empty output for a page whose text layer has {layer_chars} characters"
    return None


def openrouter_body(route: str, pdf: bytes, max_tokens: int = MAX_TOKENS) -> dict:
    """Chat Completions body for one page as a PDF."""
    return {
        "model": route,
        "max_tokens": max_tokens,
        "reasoning": {"effort": EFFORT},
        "provider": PROVIDER,
        "plugins": [{"id": "file-parser", "pdf": {"engine": "native"}}],
        "usage": {"include": True},
        "messages": [{"role": "user", "content": [
            {"type": "file", "file": {
                "filename": "page.pdf",
                "file_data": "data:application/pdf;base64," + base64.b64encode(pdf).decode()}},
            {"type": "text", "text": PROMPT},
        ]}],
    }


def openrouter_image_body(route: str, image: bytes, max_tokens: int = MAX_TOKENS) -> dict:
    """Chat Completions body for one page as a JPEG (render.py).
    Same model, routing, effort and prompt as the PDF body; no PDF plugin."""
    return {
        "model": route,
        "max_tokens": max_tokens,
        "reasoning": {"effort": EFFORT},
        "provider": PROVIDER,
        "usage": {"include": True},
        "messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {
                "url": "data:image/jpeg;base64," + base64.b64encode(image).decode()}},
            {"type": "text", "text": PROMPT},
        ]}],
    }


def batch_message_params(source: dict) -> dict:
    """/v1/messages body for one page in an OpenRouter batch (worker/parsing/batch.py).
    `source` is an Anthropic document source: {"type": "url", "url": ...} or
    {"type": "base64", "media_type": "application/pdf", "data": ...}. The model
    and provider pin are set once for the whole batch, not per item."""
    return {
        "max_tokens": MAX_TOKENS,
        "output_config": {"effort": EFFORT},
        "messages": [{"role": "user", "content": [
            {"type": "document", "source": source},
            {"type": "text", "text": PROMPT},
        ]}],
    }


def anthropic_params(model: str, pdf: bytes) -> dict:
    """Messages API params for one page: the one-time Batch rebuild
    (scripts/batch_parse.py). Same prompt, budget and effort as openrouter_body;
    thinking omitted (adaptive, as evaluated); no fallbacks (another model's
    text would break consistency, and Batches reject them anyway)."""
    return {
        "model": model,
        "max_tokens": MAX_TOKENS,
        "output_config": {"effort": EFFORT},
        "messages": [{"role": "user", "content": [
            {"type": "document", "source": {"type": "base64", "media_type": "application/pdf",
                                            "data": base64.b64encode(pdf).decode()}},
            {"type": "text", "text": PROMPT},
        ]}],
    }


def fingerprint() -> str:
    """Hash of every policy constant that changes emitted text."""
    material = {
        "prompt": PROMPT, "max_tokens": MAX_TOKENS, "effort": EFFORT,
        "provider": PROVIDER, "empty_min": EMPTY_OUTPUT_MIN_LAYER_CHARS,
        "blank_max_stream_bytes": pages.BLANK_MAX_STREAM_BYTES,
        "length_retry_max_tokens": LENGTH_RETRY_MAX_TOKENS,
        "length_retry_timeout_s": LENGTH_RETRY_TIMEOUT_S,
        "image_long_edge_px": IMAGE_LONG_EDGE_PX,
        "image_max_bytes": IMAGE_MAX_BYTES,
    }
    return hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()[:16]
