"""Stage: parse the source PDF into full text + page boundaries.

Mirrors the legacy parse exactly (app/indexing.prepare_documents PDF branch):
pages joined with '\n\n', boundaries = [{'page': n, 'end_pos': cumulative}].
Documents with no retrievable file fall back to title+summary text when the
document has a long summary (CSV-imported docs); otherwise -> needs_review.

Parse cache (issue #310 follow-up): document_texts carries three stamps
(parsed_content_hash / parse_backend / parse_model) recording what produced the
stored text. When that text was parsed from the document's CURRENT bytes by a
model parser ('mistral' or 'sonnet', whatever model or policy version), or by
the current backend, this stage re-uses the stored text and its ORIGINAL
stamps — Mistral text stays labelled 'mistral' — and skips both the download
and the parse call, the slowest, costliest stage of a re-ingest. Everything
downstream (metadata extraction, summarize/classify/embed) still runs, so a
prompt-tuning campaign re-runs the cheap stages only. Re-parsing is deliberate:
the cache misses on changed bytes, a NULL stamp (CSV-era rows, or
reingest_all --reparse), pypdf text under a model backend, empty text, and
FORCE_REPARSE=true bypasses it entirely — and drops the document's finished
parse_pages, so the pages go back to the model rather than being re-stitched.

Metadata extraction: uses the LLM (one structured-output chat_json call) to
extract title, title_en, authors, DOI, year_published, article_type,
wri_primary_office from the first ~12k chars of the PDF text. DOI is tried via
regex first (more reliable when present). url is NOT extracted from the PDF
(CSV-only field).

title/title_en are extracted TOGETHER in that one call (issue #303). A bilingual
cover page carries the title twice — e.g. a Chinese main title above an English
one — and asking only for "the title" returned both concatenated into `title`,
which summarize then translated into an equally doubled `title_en`. Splitting the
two in the extraction call is what structurally prevents that: `title` is the
native-language title alone, `title_en` the document's own English title when it
has one (a publisher's English title beats a machine translation) and a
translation otherwise. summarize._translate_title survives only as the fallback
for documents that never reach this call (no PDF) or whose call failed.

Author names are transliterated to Latin script in the same call (issue #303):
`authors` is what the admin UI and citations render, and native-script names are
not retained — a re-ingest re-extracts them from the PDF.

Provenance: the parse stage reads documents.metadata_source (jsonb mapping
field→'external'|'llm'|'human') and overwrites a field ONLY when its source is
NULL or 'llm' — never CSV-imported ('external') or human-edited ('human') values.
On re-ingest, a prior LLM extraction is overwritten by a fresh one (self-correcting).
If the LLM call fails, extraction is skipped (best-effort; the stage continues).
"""
import logging
import re
import tempfile
import unicodedata
from pathlib import Path

from psycopg.types.json import Jsonb

from app.config import get_settings
from app.db import get_pool
from worker.parsing import document
from worker.stages import audit_system_event, fetch_document, stage

logger = logging.getLogger(__name__)

# DOI pattern: matches 10.xxxx/something (the DOI prefix + suffix)
_DOI_RE = re.compile(r'10\.\d{4,}/\S+')

# Text from these backends is re-used whenever the document's bytes are
# unchanged, whatever model or policy version produced it. Re-parsing is
# deliberate: `reingest_all --ids <id> --reparse` (clears the stamp) or
# FORCE_REPARSE=true. 'mistral' is data only: the backend was removed
# 2026-12, and its rows are kept until someone chooses to re-parse them.
REUSABLE_BACKENDS = frozenset({"mistral", "sonnet"})


def _office_vocabulary(conn) -> set[str]:
    """The office tag facet — the allowed values for wri_primary_office."""
    rows = conn.execute(
        "SELECT value_id FROM tags WHERE facet = 'office' AND taxonomy_version = 'v1'"
    ).fetchall()
    return {r[0] for r in rows}


def _office_key(value: str) -> str:
    """Case-, accent- and whitespace-insensitive comparison key."""
    folded = unicodedata.normalize("NFKD", value.casefold())
    return " ".join(
        "".join(c for c in folded if not unicodedata.combining(c)).split()
    )


def _canonical_office(value: str | None, vocabulary: set[str]) -> str | None:
    """Return `value` as the vocabulary spells it, or None if it is not there.

    This is the write boundary that keeps the LLM from minting new offices: the
    dropdown users pick from is SELECT DISTINCT over this column, so an invented
    spelling becomes a permanent option (migration 1795105785000 exists because
    'WRI México' and 'WRI Mexico' both became offices). An empty vocabulary
    passes the value through — a fresh database has no office tags yet, and
    dropping every office there would lose metadata, not enforce a vocabulary.
    """
    if not value or not value.strip():
        return None
    if not vocabulary:
        return value
    key = _office_key(value)
    for candidate in sorted(vocabulary):
        if _office_key(candidate) == key:
            return candidate
    return None


def _office_prompt(vocabulary: set[str] | None) -> str:
    """Enum clause for the extraction prompt, when a vocabulary exists."""
    if not vocabulary:
        return ""
    return (
        "wri_primary_office must be EXACTLY one of these values, same spelling, "
        "or null if the text names no office: "
        + "; ".join(sorted(vocabulary))
        + ". "
    )

# The fields the LLM extracts, mapped to their DB column names.
_EXTRACT_FIELDS = ["title", "title_en", "authors", "doi", "year_published",
                   "article_type", "wri_primary_office"]

# JSON schema for the LLM structured-output call.
_EXTRACT_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "title": {"type": ["string", "null"]},
        "title_en": {"type": ["string", "null"]},
        "authors": {
            "type": ["array", "null"],
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "family_name": {"type": ["string", "null"]},
                    "given_names": {"type": ["string", "null"]},
                    "organization_name": {"type": ["string", "null"]},
                },
                "required": ["family_name", "given_names", "organization_name"],
            },
        },
        "doi": {"type": ["string", "null"]},
        "year_published": {"type": ["integer", "null"]},
        "article_type": {"type": ["string", "null"]},
        "wri_primary_office": {"type": ["string", "null"]},
    },
    "required": ["title", "title_en", "authors", "doi", "year_published",
                 "article_type", "wri_primary_office"],
}


def _extract_doi(text: str) -> str | None:
    """Extract a DOI string from text via regex. Returns '10.xxxx/something' or None."""
    match = _DOI_RE.search(text)
    if match:
        return match.group(0).rstrip('.,;:)') or None
    return None


def _format_authors(authors: object) -> str | None:
    """Convert structured model output to the DMS semicolon-delimited string."""
    if not isinstance(authors, list):
        return None

    formatted = []
    for author in authors:
        if not isinstance(author, dict):
            continue
        family = author.get("family_name")
        given = author.get("given_names")
        organization = author.get("organization_name")
        family = family.strip() if isinstance(family, str) else ""
        given = given.strip() if isinstance(given, str) else ""
        organization = organization.strip() if isinstance(organization, str) else ""

        # A model item must represent either a person or an organization.
        if organization and (family or given):
            continue
        if organization:
            formatted.append(organization)
        elif family and given:
            formatted.append(f"{family}, {given}")
        elif family or given:
            formatted.append(family or given)

    return "; ".join(formatted) or None


def _extract_metadata_llm(
    full_text: str, model: str, office_vocab: set[str] | None = None
) -> dict:
    """Extract bibliographic metadata from PDF text via one LLM call.
    Returns a dict with keys from _EXTRACT_FIELDS; values are None if not determinable.
    Raises RuntimeError if the LLM call fails (caller should catch and continue)."""
    from worker.llm import chat_json

    result = chat_json(
        system=(
            "You extract bibliographic metadata from research publication text. "
            "Return JSON with: title (the document's actual title, NOT a header, "
            "banner, or table-of-contents line), title_en, authors "
            "(an array of structured person or organization authors), doi (the DOI string if present, "
            "e.g. 10.xxxx/yyyy, else null), year_published (integer publication "
            "year if determinable, else null — use the year the document itself "
            "was published, preferring an explicit copyright or publication "
            "date such as '© 2024' or 'Published March 2024' over years of "
            "data, events, or cited works), article_type (e.g. Working Paper, "
            "Report, Article, Technical Note, Practice Note), wri_primary_office "
            "(if mentioned, else null). wri_primary_office is a GEOGRAPHIC "
            "office — e.g. WRI India, WRI Brasil, WRI China, WRI Indonesia, "
            "WRI Africa, WRI Global — never a programmatic unit or center such "
            "as 'WRI Ross Center' or 'WRI Ross Center for Sustainable Cities'; "
            "for a publication by such a unit use the geographic office it was "
            "published from, or WRI Global if unclear. "
            + _office_prompt(office_vocab)
            + "If a field is not determinable from the text, return null.\n\n"
            "TITLES. Cover pages often print the title in two languages. Never "
            "merge them into one string. Put the title in the document's own "
            "primary language, and that language ONLY, in 'title'. Put the "
            "English title in 'title_en': use the document's own English title "
            "when the cover provides one, otherwise a faithful translation of "
            "'title' preserving proper nouns, place names, and meaning. When the "
            "document is already English, 'title' and 'title_en' are the same "
            "string. A title with a subtitle is ONE title: covers often print "
            "the subtitle on its own smaller line or after a colon — that line "
            "is part of the title, not a banner. Include it, joined as "
            "'Main Title: Subtitle'. Write English titles in Headline Case "
            "(Capitalize Principal Words); keep other languages' own casing "
            "conventions. Do not add quotes, commentary, or a trailing period.\n\n"
            "AUTHORS. Return authors in document order. For a person, put the "
            "family name in 'family_name', all given names in 'given_names', "
            "and null in 'organization_name'. Separate name parts semantically "
            "regardless of the order printed in the source. Prefer a romanized "
            "form printed by the document; otherwise transliterate into the "
            "Latin alphabet. For example, '薛露露' becomes family_name='Xue', "
            "given_names='Lulu', and '陈科' becomes family_name='Chen', "
            "given_names='Ke'. For a group or institution, set only "
            "'organization_name'. Use null rather than guessing an unknown part. "
            "Never put native-script and Latin versions in the same item."
        ),
        user=f"Document text (first ~12000 chars):\n{full_text[:12000]}",
        schema=_EXTRACT_SCHEMA,
        model=model,
        max_tokens=1000,
    )
    # Normalize: ensure all expected keys exist and keep the DB contract stable.
    normalized = {f: result.get(f) for f in _EXTRACT_FIELDS}
    normalized["authors"] = _format_authors(result.get("authors"))
    return normalized


def _extract_pdf_metadata(content: bytes) -> dict:
    """Extract title, author from the PDF's embedded metadata (pypdf).
    Used only as a last-resort fallback when text extraction yields nothing.
    Returns a dict with 'title'/'authors' (None if not found)."""
    result = {"title": None, "authors": None}
    try:
        from pypdf import PdfReader
        with tempfile.NamedTemporaryFile(suffix='.pdf', delete=False) as tmp:
            tmp.write(content)
            tmp_path = tmp.name
        try:
            reader = PdfReader(tmp_path)
            meta = reader.metadata
            if meta:
                if meta.title:
                    result["title"] = str(meta.title).strip()[:300] or None
                if meta.author:
                    result["authors"] = str(meta.author).strip()[:500] or None
        finally:
            Path(tmp_path).unlink(missing_ok=True)
    except Exception:
        logger.debug("_extract_pdf_metadata: pypdf extraction failed", exc_info=True)
    return result


def _load_pdf_bytes(doc) -> bytes | None:
    settings = get_settings()
    # local-dev: intake moved files next to the intake dir
    if settings.intake_local_dir:
        local = Path(settings.intake_local_dir).parent / "documents" / Path(doc["s3_key"]).name
        if local.exists():
            return local.read_bytes()
    if settings.documents_s3_bucket:
        from app.s3_client import s3_client
        s3 = s3_client()
        try:
            return s3.get_object(Bucket=settings.documents_s3_bucket, Key=doc["s3_key"])["Body"].read()
        except s3.exceptions.NoSuchKey:
            return None
    # legacy local layout (DOCUMENTS_LOCAL_DIR)
    local = Path(settings.documents_local_dir) / Path(doc["s3_key"]).name
    return local.read_bytes() if local.exists() else None


def _parse_pdf_pypdf(content: bytes) -> tuple[str, list]:
    from llama_index.readers.file import PDFReader
    from pypdf import apply_configuration
    from pypdf.errors import LimitReachedError

    budget = get_settings().parse_pypdf_stream_budget
    with tempfile.NamedTemporaryFile(suffix=".pdf") as tmp:
        tmp.write(content)
        tmp.flush()
        try:
            # pypdf caps content-stream parsing at 2M tokens by default. A
            # desktop-publishing export positions every glyph, so a single
            # page's stream can need several million and the whole document
            # failed with LimitReachedError (sample PDF: 4.8M tokens on a
            # 22 MB stream). Raise the per-stream budget; pypdf's declared-
            # length and decoding caps still bound memory independently.
            with apply_configuration(
                stream_parsing_work_maximum_count=budget
            ):
                pages = PDFReader().load_data(tmp.name)
        except Exception as exc:
            # llama_index retries under tenacity, so the real cause is chained.
            # Name the knob: the bare "Reached maximum number of tokens per
            # stream" gives an operator nothing to act on.
            cause = exc.__cause__
            if isinstance(cause, LimitReachedError):
                raise RuntimeError(
                    f"PDF content stream exceeds PARSE_PYPDF_STREAM_BUDGET="
                    f"{budget} tokens ({cause}); raise the budget, or re-parse "
                    "this document with PARSE_BACKEND=sonnet"
                ) from exc
            raise
    page_texts, boundaries, pos = [], [], 0
    for i, page in enumerate(pages):
        text = page.text.strip()
        if text:
            page_texts.append(text)
            pos += len(text) + 2
            boundaries.append({"page": i + 1, "end_pos": pos - 2})
    return "\n\n".join(page_texts), boundaries


def _parse_pdf(content: bytes) -> tuple[str, list]:
    """The text-layer parser (PARSE_BACKEND=pypdf). The sonnet backend goes
    through _parse_sonnet, page by page."""
    return _parse_pdf_pypdf(content)


def _parse_sonnet(doc, mode: str):
    """ParsedText, document.DEFERRED, or None when there is no file."""
    return document.parse_with_pages(doc, mode, lambda: _load_pdf_bytes(doc))


def _parse_model(settings) -> str:
    """The stamp for NEWLY parsed text: '<model>+<policy version>' for sonnet,
    empty for pypdf. Recorded for provenance; it does not decide re-use."""
    if settings.parse_backend != "sonnet":
        return ""
    from worker.parsing.policy import POLICY_VERSION
    return f"{settings.parse_model}+{POLICY_VERSION}"


def _cached_parse(conn, doc) -> tuple[str, list, str, str] | None:
    """Re-usable stored text and its ORIGINAL stamps, or None (parse afresh).

    Re-used when the stored text was parsed from these exact bytes
    (parsed_content_hash == content_hash) by a model parser, or by the current
    backend. Misses on changed bytes, a NULL stamp (CSV-era rows, or
    reingest_all --reparse), pypdf text under a model backend, empty text, and
    FORCE_REPARSE=true.
    """
    settings = get_settings()
    if settings.force_reparse or not doc.get("content_hash"):
        return None
    row = conn.execute(
        """SELECT full_text, page_boundaries, parsed_content_hash, parse_backend, parse_model
           FROM document_texts WHERE document_id = %s""",
        (doc["id"],),
    ).fetchone()
    if row is None:
        return None
    full_text, boundaries, parsed_hash, backend, model = row
    if parsed_hash is None or parsed_hash != doc["content_hash"]:
        return None
    if backend not in REUSABLE_BACKENDS and backend != settings.parse_backend:
        return None
    if not (full_text or "").strip():
        return None
    return full_text, list(boundaries or []), backend, model or ""


@stage("parse")
def run(document_id):
    from worker.queue import parse_mode_for   # here: worker.queue imports worker.stages
    settings = get_settings()
    with get_pool().connection() as conn:
        doc = fetch_document(conn, document_id)
        cached = _cached_parse(conn, doc)
        mode = parse_mode_for(conn, document_id)
    # The sonnet parse makes many model calls: no connection is held across it.
    parsed = None
    if cached is None and settings.parse_backend == "sonnet":
        parsed = _parse_sonnet(doc, mode)
        if parsed == document.DEFERRED:
            logger.info(f"{doc['external_id']}: parse deferred to the nightly batch")
            return document.DEFERRED
    with get_pool().connection() as conn:
        content = None
        kept_backend = kept_model = None
        notes = None
        if cached is not None:
            # Unchanged bytes: re-use the stored text and skip the download AND
            # the parse call. Everything downstream still runs — metadata
            # extraction below, then summarize/classify/embed under whatever
            # prompts are current. That is the point: a prompt-tuning re-ingest
            # campaign re-runs the cheap stages, not the parse.
            full_text, boundaries, kept_backend, kept_model = cached
            logger.info(f"{doc['external_id']}: parse cache hit ({kept_backend}), re-using stored text")
            # PDF-derived text, so the LLM metadata extraction below still applies.
            from_pdf = True
        elif parsed is not None:
            full_text, boundaries, notes = parsed.full_text, parsed.boundaries, parsed.notes
            from_pdf = True
        else:
            content = _load_pdf_bytes(doc)
            from_pdf = content is not None
            if content is not None:
                full_text, boundaries = _parse_pdf(content)
            else:
                src = doc["source_metadata"] or {}
                summary = (src.get("metadata") or {}).get("summary") or src.get("summary") or ""
                if not summary:
                    logger.warning(f"{doc['external_id']}: no file and no summary -> needs_review")
                    conn.execute("UPDATE documents SET status='needs_review', updated_at=now() WHERE id=%s AND status <> 'withdrawn'",
                                 (document_id,))
                    return "needs_review"
                full_text, boundaries = f"{doc['title']}\n\n{summary}", []
        if not full_text.strip():
            # Even with no extractable text, try PDF embedded metadata (pypdf).
            content = content if content is not None else _load_pdf_bytes(doc)
            if content is not None:
                try:
                    meta = _extract_pdf_metadata(content)
                    if meta["title"]:
                        conn.execute(
                            """UPDATE documents SET title = %s
                               WHERE id = %s AND (metadata_source->>'title' IS NULL OR metadata_source->>'title' = 'llm')""",
                            (meta["title"], document_id),
                        )
                        conn.execute(
                            """UPDATE documents SET metadata_source = metadata_source || jsonb_build_object('title', 'llm')
                               WHERE id = %s AND (metadata_source->>'title' IS NULL OR metadata_source->>'title' = 'llm')""",
                            (document_id,),
                        )
                    if meta["authors"]:
                        conn.execute(
                            """UPDATE documents SET authors = %s
                               WHERE id = %s AND (metadata_source->>'authors' IS NULL OR metadata_source->>'authors' = 'llm')""",
                            (meta["authors"], document_id),
                        )
                        conn.execute(
                            """UPDATE documents SET metadata_source = metadata_source || jsonb_build_object('authors', 'llm')
                               WHERE id = %s AND (metadata_source->>'authors' IS NULL OR metadata_source->>'authors' = 'llm')""",
                            (document_id,),
                        )
                except Exception:
                    pass
            conn.execute("UPDATE documents SET status='needs_review', updated_at=now() WHERE id=%s AND status <> 'withdrawn'",
                         (document_id,))
            return "needs_review"

        office_vocab = _office_vocabulary(conn) if from_pdf else set()

    # Metadata extraction is a model call too: release the read connection
    # before calling it, then use a fresh transaction for the guarded writes.
    meta = None
    if from_pdf:
        try:
            meta = _extract_metadata_llm(full_text, settings.worker_llm_model, office_vocab)
        except Exception:
            logger.warning(f"{doc['external_id']}: LLM metadata extraction failed (non-fatal)", exc_info=True)

    with get_pool().connection() as conn:
        # LLM metadata extraction (best-effort). Overwrites a field only when its
        # provenance is NULL or 'llm' — never CSV ('external') or human ('human').
        # On re-ingest, a prior LLM extraction is overwritten (self-correcting).
        if meta is not None:
            try:
                # DOI: prefer the regex hit (more reliable when present) over the LLM.
                regex_doi = _extract_doi(full_text[:12000])
                if regex_doi:
                    meta["doi"] = regex_doi

                # Office: confined to the tag facet. An office the vocabulary does
                # not contain is dropped rather than becoming a new dropdown option.
                raw_office = meta.get("wri_primary_office")
                meta["wri_primary_office"] = _canonical_office(
                    raw_office, office_vocab
                )
                if raw_office and not meta["wri_primary_office"]:
                    logger.info(
                        f"{doc['external_id']}: office {raw_office!r} is not in the "
                        "office vocabulary -> null (add the tag to accept it)"
                    )

                # Capture current values BEFORE overwriting so the audit records a
                # genuine before/after (advisory 2: filter no-op re-ingests).
                old_row = conn.execute(
                    f"SELECT {', '.join(_EXTRACT_FIELDS)} FROM documents WHERE id=%s",
                    (document_id,),
                ).fetchone()
                old_values = dict(zip(_EXTRACT_FIELDS, old_row))

                changes = []  # (field, old, new) — fields the guard actually overwrote AND changed
                for field in _EXTRACT_FIELDS:
                    value = meta.get(field)
                    if value is None:
                        continue
                    # Overwrite the column value only if provenance is NULL or 'llm'.
                    # Advisory 1: the collect decision keys off THIS statement's rowcount.
                    cur = conn.execute(
                        f"""UPDATE documents SET {field} = %s
                            WHERE id = %s AND (metadata_source->>'{field}' IS NULL OR metadata_source->>'{field}' = 'llm')""",
                        (value, document_id),
                    )
                    # Record provenance as 'llm' ONLY for fields we actually overwrote
                    # (same guard — don't clobber 'external'/'human' provenance).
                    conn.execute(
                        f"""UPDATE documents SET metadata_source = metadata_source || jsonb_build_object('{field}', 'llm')
                            WHERE id = %s AND (metadata_source->>'{field}' IS NULL OR metadata_source->>'{field}' = 'llm')""",
                        (document_id,),
                    )
                    # Audit only genuinely-overwritten fields: rowcount==1 (guard passed)
                    # AND old != new (advisory 2: drop before==after no-op re-ingests).
                    if cur.rowcount == 1 and old_values[field] != value:
                        changes.append((field, old_values[field], value))

                if changes:
                    audit_system_event(
                        conn, document_id, "update",
                        {field: old for field, old, _ in changes},
                        {field: new for field, _, new in changes},
                    )

                if meta.get("title"):
                    logger.info(f"{doc['external_id']}: LLM extracted title='{str(meta['title'])[:80]}'")
            except Exception:
                logger.warning(f"{doc['external_id']}: LLM metadata extraction failed (non-fatal)", exc_info=True)

        # Stamp what produced this text (bytes + parser identity) so an
        # unchanged re-ingest can skip the parse call. Stamps are NULL when the
        # text did not come from a hashed PDF (CSV-era summary fallback), which
        # is exactly the miss the read path wants.
        stamp_hash = doc["content_hash"] if from_pdf else None
        # A re-used row keeps the stamps it had: Mistral text stays labelled
        # 'mistral' so the corpus never claims a parser that did not run.
        if kept_backend is not None:
            stamp_backend, stamp_model = kept_backend, kept_model
        else:
            stamp_backend, stamp_model = settings.parse_backend, _parse_model(settings)
        conn.execute(
            """INSERT INTO document_texts
                   (document_id, full_text, page_boundaries, char_count,
                    parsed_content_hash, parse_backend, parse_model, parse_notes)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (document_id) DO UPDATE
               SET full_text = EXCLUDED.full_text, page_boundaries = EXCLUDED.page_boundaries,
                   char_count = EXCLUDED.char_count,
                   parsed_content_hash = EXCLUDED.parsed_content_hash,
                   parse_backend = EXCLUDED.parse_backend, parse_model = EXCLUDED.parse_model,
                   parse_notes = CASE WHEN %s THEN document_texts.parse_notes
                                      ELSE EXCLUDED.parse_notes END""",
            (document_id, full_text, Jsonb(boundaries), len(full_text),
             stamp_hash,
             stamp_backend if stamp_hash else None,
             stamp_model if stamp_hash else None,
             Jsonb(notes) if notes else None,
             kept_backend is not None),
        )
        # Record the pre-ingest status on the open job BEFORE flipping to
        # 'processing', so publish can restore a previously-searchable doc
        # instead of unpublishing it (issue #310). First write per job wins:
        # a reaped/retried parse re-runs with the doc already 'processing',
        # and overwriting would lose the real prior status.
        # Across jobs (#563): a job that failed after this point left the doc
        # 'processing', so a NEW job for it (reingest_all, admin re-enqueue)
        # inherits the status the newest earlier job recorded. Without this,
        # publish sees 'processing', parks a searchable doc in needs_review,
        # and it silently leaves search. Earlier rows that recorded
        # 'processing' (written before this fix) are skipped, not inherited.
        conn.execute(
            """UPDATE ingestion_jobs SET prior_status = CASE
                   WHEN d.status = 'processing' THEN COALESCE(
                       (SELECT p.prior_status FROM ingestion_jobs p
                         WHERE p.document_id = d.id AND p.id <> ingestion_jobs.id
                           AND p.prior_status IS NOT NULL
                           AND p.prior_status <> 'processing'
                         ORDER BY p.created_at DESC LIMIT 1),
                       d.status)
                   ELSE d.status END
               FROM documents d
               WHERE d.id = %s AND ingestion_jobs.document_id = d.id
                 AND ingestion_jobs.status = 'running'
                 AND ingestion_jobs.prior_status IS NULL""",
            (document_id,))
        conn.execute(
            "UPDATE documents SET status='processing', updated_at=now() WHERE id=%s AND status <> 'withdrawn'",
            (document_id,))
    if parsed is not None:
        try:
            from worker.parsing import pagefiles
            pagefiles.delete(parsed.page_keys)
        except Exception:  # noqa: BLE001: leftover page files cost storage, not correctness
            logger.warning(f"{doc['external_id']}: page file cleanup failed", exc_info=True)
    return None
