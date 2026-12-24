"""parse_pages reads and writes. Every function takes an open connection and
runs short statements; callers never hold it across a model call."""
from dataclasses import dataclass

from psycopg.types.json import Jsonb


@dataclass(frozen=True)
class NewPage:
    page_number: int
    s3_key: str
    layer_chars: int
    oversized: bool


@dataclass
class PageRow:
    id: object
    page_number: int
    status: str
    s3_key: str
    layer_chars: int
    oversized: bool
    text: str | None
    method: str | None
    finish: str | None
    attempts: int
    cost: float | None
    input_tokens: int | None
    output_tokens: int | None
    reasoning_tokens: int | None
    flags: list


_COLS = ("id, page_number, status, s3_key, layer_chars, oversized, text, method, finish, "
         "attempts, cost, input_tokens, output_tokens, reasoning_tokens, flags")


def load(conn, document_id, content_hash: str) -> list[PageRow]:
    rows = conn.execute(
        f"SELECT {_COLS} FROM parse_pages WHERE document_id=%s AND content_hash=%s ORDER BY page_number",
        (document_id, content_hash)).fetchall()
    return [PageRow(
        id, page_number, status, s3_key, layer_chars, oversized, text, method, finish, attempts,
        float(cost) if cost is not None else None, input_tokens, output_tokens, reasoning_tokens,
        list(flags or []),
    ) for (id, page_number, status, s3_key, layer_chars, oversized, text, method, finish, attempts,
           cost, input_tokens, output_tokens, reasoning_tokens, flags) in rows]


def insert_split(conn, document_id, content_hash: str, pages: list[NewPage]) -> None:
    """One row per non-blank page, in one transaction; existing rows are kept."""
    with conn.transaction():
        for p in pages:
            conn.execute(
                """INSERT INTO parse_pages (document_id, content_hash, page_number, s3_key, layer_chars, oversized)
                   VALUES (%s, %s, %s, %s, %s, %s)
                   ON CONFLICT (document_id, content_hash, page_number) DO NOTHING""",
                (document_id, content_hash, p.page_number, p.s3_key, p.layer_chars, p.oversized))


def save(conn, row_id, outcome) -> None:
    """Store a ladder outcome. Its attempts and cost already include any batch
    attempt it started from (document._first), so they replace the row's."""
    conn.execute(
        """UPDATE parse_pages SET status=%s, method=%s, text=%s, finish=%s, attempts=%s, cost=%s,
                  error=%s, input_tokens=%s, output_tokens=%s, reasoning_tokens=%s, quality=%s,
                  flags=%s, parked_at=NULL, updated_at=now()
           WHERE id=%s""",
        (outcome.status, outcome.method, outcome.text, outcome.finish, outcome.attempts, outcome.cost,
         outcome.error, outcome.input_tokens, outcome.output_tokens, outcome.reasoning_tokens,
         outcome.quality, Jsonb(outcome.flags), row_id))


def delete_for_documents(conn, document_ids: list, statuses: tuple) -> int:
    """Drop these documents' parse rows in the given statuses (a forced reparse
    passes FINISHED: it keeps pending work and paid batch replies)."""
    return conn.execute("DELETE FROM parse_pages WHERE document_id = ANY(%s) AND status = ANY(%s)",
                        (document_ids, list(statuses))).rowcount
