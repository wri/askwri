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


_encoder = None
_encoder_failed = False
_encoder_lock = threading.Lock()


def _get_encoder():
    """cl100k_base encoder for pre-send token estimates, or None.

    Loaded from llama-index's bundled tiktoken cache (it ships inside the
    llama-index-core wheel), so this works offline in the deploy image. If
    tiktoken or the cache is missing we return None and the caller falls back
    to a character-class bound.
    """
    global _encoder, _encoder_failed
    if _encoder is not None or _encoder_failed:
        return _encoder
    with _encoder_lock:
        if _encoder is not None or _encoder_failed:
            return _encoder
        try:
            import os

            import llama_index.core
            import tiktoken

            if "TIKTOKEN_CACHE_DIR" not in os.environ:
                cache = os.path.join(
                    os.path.dirname(os.path.abspath(llama_index.core.__file__)),
                    "_static", "tiktoken_cache",
                )
                if os.path.isdir(cache):
                    os.environ["TIKTOKEN_CACHE_DIR"] = cache
            _encoder = tiktoken.get_encoding("cl100k_base")
        except Exception:  # noqa: BLE001 — an estimate must never break embedding
            logger.warning("tiktoken unavailable — pacing on a character bound")
            _encoder_failed = True
    return _encoder


# Cohere embed-v4 does not use cl100k_base, so a raw tiktoken count is a
# proxy, not a guarantee. The multiplier keeps the pre-send estimate an upper
# bound across tokenizer differences (measured: cl100k over-counts Hindi by
# ~1.8x, but English/code run closer to parity).
_ESTIMATE_SAFETY = 1.25


def _estimate_tokens(texts: List[str]) -> int:
    """Conservative pre-send token estimate for one InvokeModel batch.

    The pacer has to decide BEFORE the call whether the batch fits the
    window; the billed count only arrives in the response header, too late to
    prevent a throttled request. cl100k_base is a far closer proxy than
    chars/N for non-Latin scripts (chars/2 under-counted the ask-hin0 Hindi
    document by ~2x), and the safety multiplier keeps it an upper bound.
    """
    encoder = _get_encoder()
    if encoder is not None:
        try:
            count = sum(len(encoder.encode(t, disallowed_special=()))
                        for t in texts)
            return max(1, int(count * _ESTIMATE_SAFETY))
        except Exception:  # noqa: BLE001 — fall through to the character bound
            pass
    # Fallback: character-class bound. ASCII runs ~0.75 tok/char worst case
    # (base64/punctuation); non-ASCII up to ~2.5 (emoji), ~1.2 for CJK.
    total = 0.0
    for t in texts:
        non_ascii = sum(1 for c in t if ord(c) > 127)
        total += (len(t) - non_ascii) * 0.75 + non_ascii * 2.5
    return max(1, int(total))


def _split_to_budget(texts: List[str]) -> List[List[str]]:
    """Split a batch whose estimate exceeds the TPM budget into sub-batches.

    The pacer cannot wait out a batch larger than the whole window: with an
    empty window it sends immediately (the deadlock guard in wait_for), which
    is exactly the throttle this pacing exists to prevent. The batch-size cap
    is by TEXT COUNT, not tokens, so a 96-text batch can exceed 150k tokens.
    Splitting keeps every call inside the budget so the pacer can pace it.

    A single text larger than the budget cannot be split further and is sent
    as-is (the deadlock guard covers it).
    """
    budget = get_settings().bedrock_embed_tpm
    if budget <= 0 or len(texts) <= 1 or _estimate_tokens(texts) <= budget:
        return [texts]
    mid = len(texts) // 2
    return _split_to_budget(texts[:mid]) + _split_to_budget(texts[mid:])


class _TokenPacer:
    """Rolling-window pacer for bulk document embeds.

    Bedrock's on-demand embed-v4 bucket is 150k tokens/min (300k on the
    cross-region inference profile). A single large document can exceed that
    on its own — sample hindi document is 560 chunks = 252,058 billed tokens
    — so firing batches back-to-back throttles no matter how many retries are
    configured: retries only help when the burst fits the bucket.

    Pacing uses a conservative pre-send estimate (see _estimate_tokens) to
    decide whether a batch fits, then corrects the rolling window with the
    REAL billed count (the x-amzn-bedrock-input-token-count header) once the
    call returns. The estimate has to be an upper bound: the header arrives
    too late to prevent a request that already exceeded the bucket.

    The estimate is RESERVED atomically under the same lock that checks the
    window (see wait_for), so two concurrent callers cannot both observe room
    and then both send. The worker runs reclassification in a
    ThreadPoolExecutor, so without the reservation a burst of embed_one calls
    could overshoot the account bucket even though each one individually fit.

    A budget of 0 disables pacing (tests, or a provisioned-throughput setup).
    """

    def __init__(self, budget_per_minute: int):
        self._budget = budget_per_minute
        self._window: deque = deque()
        self._lock = threading.Lock()

    def wait_for(self, estimated_tokens: int):
        """Block until `estimated_tokens` fit, then RESERVE them atomically.

        Returns a reservation handle to pass to `reconcile`, or None when
        pacing is disabled. The reservation is appended under the same lock
        that checks the window, so a concurrent caller sees it and waits
        instead of also passing the check.
        """
        if self._budget <= 0:
            return None
        while True:
            with self._lock:
                now = time.monotonic()
                while self._window and now - self._window[0][0] >= _WINDOW_S:
                    self._window.popleft()
                used = sum(t for _, t in self._window)
                if used + estimated_tokens <= self._budget or not self._window:
                    reservation = [now, estimated_tokens]
                    self._window.append(reservation)
                    return reservation
                sleep_for = _WINDOW_S - (now - self._window[0][0])
            time.sleep(max(sleep_for, 0.05))

    def reconcile(self, reservation, billed_tokens: int) -> None:
        """Replace a reservation's estimate with the REAL billed count.

        `reservation` is the handle from `wait_for`; None means the call was
        not paced (the query path) and the billed count is appended directly.
        """
        if self._budget <= 0:
            return
        with self._lock:
            if reservation is not None:
                reservation[1] = max(0, billed_tokens)
            elif billed_tokens > 0:
                self._window.append([time.monotonic(), billed_tokens])

    def release(self, reservation) -> None:
        """Drop a reservation whose call failed (nothing was billed).

        Without this a failed call would hold its estimate in the window for
        a full minute, blocking the retry that is about to follow.
        """
        if self._budget <= 0 or reservation is None:
            return
        with self._lock:
            try:
                self._window.remove(reservation)
            except ValueError:
                pass  # already aged out

    def record(self, tokens: int) -> None:
        """Append a token count directly (tests, seeding)."""
        if self._budget <= 0 or tokens <= 0:
            return
        with self._lock:
            self._window.append([time.monotonic(), tokens])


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


def _invoke(texts: List[str], input_type: str, *, pace: bool = True
            ) -> tuple[List[List[float]], int]:
    """One InvokeModel call -> (vectors, billed input tokens).

    Paced here rather than in embed_documents so EVERY embed-v4 call shares
    the account's TPM window: embed_one (tag/classify) draws from the same
    quota, and leaving it unpaced let a document batch overflow the bucket
    right after a reclassification burst.

    `pace=False` still RECORDS the billed tokens but never blocks. The query
    path uses it: a single query is tens of tokens against a 150k window, so
    waiting buys nothing, while blocking a /query for up to a minute behind a
    bulk re-embed in the same process would be a latency regression.

    The estimate is reserved atomically before the call and reconciled with
    the billed header afterward, so concurrent callers cannot both pass the
    window check and overshoot the bucket.
    """
    settings = get_settings()
    pacer = _get_pacer()
    reservation = pacer.wait_for(_estimate_tokens(texts)) if pace else None
    body = json.dumps({
        "texts": texts,
        "input_type": input_type,
        "truncate": "END",
        "embedding_types": ["float"],
    })
    try:
        response = get_client().invoke_model(
            modelId=settings.bedrock_embed_model_id, body=body,
        )
    except Exception:
        # Nothing was billed, so free the reservation instead of holding it
        # for a minute and blocking the retry.
        pacer.release(reservation)
        raise
    # Billed tokens come back in a Bedrock response header, not the Cohere
    # payload. A missing header records 0 tokens — visible in usage.calls
    # rather than silently absent.
    headers = response.get("ResponseMetadata", {}).get("HTTPHeaders", {})
    tokens = int(headers.get("x-amzn-bedrock-input-token-count") or 0)
    pacer.reconcile(reservation, tokens)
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
    every retry fails the same way. Pacing lives in _invoke so every
    embed-v4 call shares the window.
    """
    vectors: List[List[float]] = []
    step = _batch_size()
    total_tokens = 0
    for i in range(0, len(texts), step):
        for batch in _split_to_budget(texts[i:i + step]):
            batch_vectors, tokens = _invoke(batch, "search_document")
            total_tokens += tokens
            vectors.extend(batch_vectors)
    if total_tokens:
        logger.info(f"embed_documents: {len(texts)} texts, {total_tokens} billed tokens")
    return vectors


@lru_cache(maxsize=256)
def _embed_query_cached(text: str) -> tuple:
    return tuple(_invoke([text], "search_query", pace=False)[0][0])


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
