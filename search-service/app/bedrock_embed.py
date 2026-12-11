"""Cohere embed-v4 via AWS Bedrock — the v3 dense lane (spec §4/§5).

A thin API client shared by the worker embed stage (document encoding) and
the query-side dense retriever (query encoding). NO self-hosted model: the
search-service stays model-free and calls Bedrock + Postgres.

Region nuance (spec §5): infra runs in us-east-2; embed-v4 is hosted in
us-east-1/eu/tokyo. The client targets settings.bedrock_embed_region with an
explicit endpoint_url — explicit because local dev sets AWS_ENDPOINT_URL for
MinIO (S3), which boto3 would otherwise apply to Bedrock too.
"""
import json
import logging
import threading
import time
from collections import deque
from functools import lru_cache
from typing import List

from app import usage_meter
from app.config import get_settings

logger = logging.getLogger(__name__)

COHERE_EMBED_MODEL_NAME = "cohere-embed-v4"   # document_chunks.embedding_model value
COHERE_EMBED_DIMENSION = 1536
_MAX_TEXTS_PER_CALL = 96                       # Cohere embed API cap
_WINDOW_S = 60.0                               # Bedrock quota window


def _batch_size() -> int:
    """Per-call batch for bulk document embeds. 96-text bursts blow the
    Bedrock tokens/min bucket on large docs (whole worker jobs errored on
    ThrottlingException, 2026-07-22) — BEDROCK_EMBED_BATCH_SIZE lowers the
    burst; the Cohere API cap (96) is the ceiling."""
    return max(1, min(get_settings().bedrock_embed_batch_size,
                      _MAX_TEXTS_PER_CALL))


class _TokenPacer:
    """Rolling-window pacer for bulk document embeds.

    Bedrock's on-demand embed-v4 bucket is 150k tokens/min (300k on the
    cross-region inference profile). A single large document can exceed that
    on its own — sample hindi document is 560 chunks = 252,058 billed tokens
    — so firing batches back-to-back throttles no matter how many retries are
    configured: retries only help when the burst fits the bucket. Pacing on
    the REAL billed count (the x-amzn-bedrock-input-token-count header) makes
    a large document take longer instead of failing the job.

    A budget of 0 disables pacing (tests, or a provisioned-throughput setup).
    """

    def __init__(self, budget_per_minute: int):
        self._budget = budget_per_minute
        self._window: deque = deque()
        self._lock = threading.Lock()

    def wait_for(self, estimated_tokens: int) -> None:
        """Block until `estimated_tokens` more fit in the rolling window."""
        if self._budget <= 0:
            return
        while True:
            with self._lock:
                now = time.monotonic()
                while self._window and now - self._window[0][0] >= _WINDOW_S:
                    self._window.popleft()
                used = sum(t for _, t in self._window)
                if used + estimated_tokens <= self._budget or not self._window:
                    return
                sleep_for = _WINDOW_S - (now - self._window[0][0])
            time.sleep(max(sleep_for, 0.05))

    def record(self, tokens: int) -> None:
        if self._budget <= 0 or tokens <= 0:
            return
        with self._lock:
            self._window.append((time.monotonic(), tokens))


_pacer = None
_pacer_budget = None
_pacer_lock = threading.Lock()


def _get_pacer() -> _TokenPacer:
    """Process-wide pacer, rebuilt only when the configured budget changes.

    Shared across documents on purpose: the quota is per account/region, so
    two documents embedded back-to-back must share one window.
    """
    global _pacer, _pacer_budget
    budget = get_settings().bedrock_embed_tpm
    with _pacer_lock:
        if _pacer is None or _pacer_budget != budget:
            _pacer = _TokenPacer(budget)
            _pacer_budget = budget
        return _pacer

_client = None
_client_lock = threading.Lock()


def _botocore_config():
    """Tuned timeouts + retries (L0 latency): botocore defaults are 60s
    read timeouts and legacy retries — a stalled call blocks a /query up
    to a minute before the degradation paths can trigger. Bulk jobs
    (re-embed, worker drains) still control pacing via AWS_RETRY_MODE /
    AWS_MAX_ATTEMPTS env, which take precedence when set."""
    import os

    from botocore.config import Config

    mode = os.environ.get("AWS_RETRY_MODE", "standard")
    attempts = int(os.environ.get("AWS_MAX_ATTEMPTS", "2"))
    return Config(connect_timeout=2, read_timeout=10,
                  retries={"mode": mode, "max_attempts": attempts},
                  max_pool_connections=10)


def get_client():
    """Lazy singleton bedrock-runtime client pinned to the embed region."""
    global _client
    if _client is None:
        with _client_lock:
            if _client is None:
                import boto3

                region = get_settings().bedrock_embed_region
                _client = boto3.client(
                    "bedrock-runtime",
                    region_name=region,
                    endpoint_url=f"https://bedrock-runtime.{region}.amazonaws.com",
                    config=_botocore_config(),
                )
    return _client


def _invoke(texts: List[str], input_type: str) -> tuple[List[List[float]], int]:
    """One InvokeModel call -> (vectors, billed input tokens)."""
    settings = get_settings()
    body = json.dumps({
        "texts": texts,
        "input_type": input_type,
        "truncate": "END",
        "embedding_types": ["float"],
    })
    response = get_client().invoke_model(
        modelId=settings.bedrock_embed_model_id, body=body,
    )
    # Billed tokens come back in a Bedrock response header, not the Cohere
    # payload. A missing header records 0 tokens — visible in usage.calls
    # rather than silently absent.
    headers = response.get("ResponseMetadata", {}).get("HTTPHeaders", {})
    tokens = int(headers.get("x-amzn-bedrock-input-token-count") or 0)
    usage_meter.record_tokens(
        f"embed:{input_type}", settings.bedrock_embed_model_id,
        input_tokens=tokens,
    )
    payload = json.loads(response["body"].read())
    return payload["embeddings"]["float"], tokens


def embed_documents(texts: List[str]) -> List[List[float]]:
    """Encode document chunks (input_type=search_document), batched + paced.

    Batches are paced against BEDROCK_EMBED_TPM so one large document cannot
    exceed the Bedrock tokens/min bucket (see _TokenPacer). Without pacing a
    560-chunk document fires 252k tokens in seconds against a 150k bucket and
    every retry fails the same way.
    """
    vectors: List[List[float]] = []
    step = _batch_size()
    pacer = _get_pacer()
    total_tokens = 0
    for i in range(0, len(texts), step):
        batch = texts[i:i + step]
        # Conservative estimate (~2 chars/token). Real counts are recorded
        # after each call, so the window self-corrects.
        pacer.wait_for(max(1, sum(len(t) for t in batch) // 2))
        batch_vectors, tokens = _invoke(batch, "search_document")
        pacer.record(tokens)
        total_tokens += tokens
        vectors.extend(batch_vectors)
    if total_tokens:
        logger.info(f"embed_documents: {len(texts)} texts, {total_tokens} billed tokens")
    return vectors


@lru_cache(maxsize=256)
def _embed_query_cached(text: str) -> tuple:
    return tuple(_invoke([text], "search_query")[0][0])


def embed_query(text: str) -> List[float]:
    """Encode one query (input_type=search_query). LRU-cached (L0 latency):
    repeat queries — re-searches, eval loops — skip the Bedrock hop.
    Returns a fresh list so callers can't mutate the cached vector."""
    return list(_embed_query_cached(text))


def embed_one(text: str) -> List[float]:
    """Encode a single text as a search document (for tag embeddings).

    Uses input_type=search_document (not search_query like embed_query) so
    tag embeddings match the same input_type as document chunks, making
    doc↔tag cosine similarity meaningful. Not cached — tag embedding builds
    are infrequent and always replace the prior vector."""
    return _invoke([text], "search_document")[0][0]


class BedrockCohereQueryEmbedding:
    """Adapter with the llama_index embed-model surface PgVectorRetriever uses."""

    def get_query_embedding(self, query: str) -> List[float]:
        return embed_query(query)
