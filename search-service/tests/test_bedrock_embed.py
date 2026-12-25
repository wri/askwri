"""v3 B1 (spec §10): dense lane swaps to Cohere embed-v4 via AWS Bedrock.

Config-driven model selection; the provider is a thin Bedrock API client —
NO self-hosted models (spec §0.1). Sparse lane is untouched. boto3 is
stubbed; no AWS calls happen here.
"""
import json

import pytest

from app.config import get_settings


@pytest.fixture(autouse=True)
def _clear_settings_cache():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


# --- config ---------------------------------------------------------------

def test_embedding_model_defaults_to_cohere_embed_v4(monkeypatch):
    from app.config import Settings

    monkeypatch.delenv("EMBEDDING_MODEL", raising=False)
    # _env_file=None: local .env.local pins EMBEDDING_MODEL until the
    # re-embed cutover; this asserts the shipped DEFAULT, not the local pin.
    settings = Settings(_env_file=None)
    assert settings.embedding_model == "cohere-embed-v4"
    assert settings.embedding_dimension == 1536


def test_embedding_model_rollback_to_openai(monkeypatch):
    """3-small rows/index stay until cutover is validated — the old model
    must remain selectable for rollback."""
    monkeypatch.setenv("EMBEDDING_MODEL", "text-embedding-3-small")
    settings = get_settings()
    assert settings.embedding_model == "text-embedding-3-small"
    assert settings.embedding_dimension == 1536


def test_bedrock_embed_settings_defaults(monkeypatch):
    for var in ("BEDROCK_EMBED_REGION", "BEDROCK_EMBED_MODEL_ID"):
        monkeypatch.delenv(var, raising=False)
    settings = get_settings()
    # infra is us-east-2; embed-v4 lives in us-east-1 (spec §5 region nuance)
    assert settings.bedrock_embed_region == "us-east-1"
    assert settings.bedrock_embed_model_id == "cohere.embed-v4:0"


# --- provider -------------------------------------------------------------

class _StubBedrockClient:
    """Records InvokeModel calls; returns one 1536-d vector per input text."""

    def __init__(self):
        self.calls = []

    def invoke_model(self, modelId, body, **kw):
        payload = json.loads(body)
        self.calls.append({"modelId": modelId, "body": payload})
        n = len(payload["texts"])
        return {
            "body": _StubStream(json.dumps(
                {"embeddings": {"float": [[0.5] * 1536 for _ in range(n)]}}
            ))
        }


class _StubStream:
    def __init__(self, payload):
        self._payload = payload

    def read(self):
        return self._payload


def test_embed_documents_batches_at_96(monkeypatch):
    import app.bedrock_embed as be

    stub = _StubBedrockClient()
    monkeypatch.setattr(be, "get_client", lambda: stub)

    texts = [f"text {i}" for i in range(100)]
    vectors = be.embed_documents(texts)

    assert len(vectors) == 100
    assert len(vectors[0]) == 1536
    # Cohere embed caps at 96 texts per call
    assert [len(c["body"]["texts"]) for c in stub.calls] == [96, 4]
    assert all(c["body"]["input_type"] == "search_document" for c in stub.calls)


def test_embed_documents_batch_size_configurable(monkeypatch):
    """Bulk jobs (worker embed stage, re-embeds) must be able to shrink the
    per-call burst: 96-chunk bursts blow the Bedrock tokens/min bucket on
    large docs and error whole jobs (Phase 1 re-ingest, 2026-07-22). The
    default stays 96 (the Cohere API cap); BEDROCK_EMBED_BATCH_SIZE lowers
    it, values above 96 are clamped to the API cap."""
    from app.config import get_settings
    import app.bedrock_embed as be

    stub = _StubBedrockClient()
    monkeypatch.setattr(be, "get_client", lambda: stub)
    monkeypatch.setenv("BEDROCK_EMBED_BATCH_SIZE", "24")
    get_settings.cache_clear()

    vectors = be.embed_documents([f"text {i}" for i in range(50)])
    assert len(vectors) == 50
    assert [len(c["body"]["texts"]) for c in stub.calls] == [24, 24, 2]

    stub.calls.clear()
    monkeypatch.setenv("BEDROCK_EMBED_BATCH_SIZE", "500")
    get_settings.cache_clear()
    be.embed_documents([f"text {i}" for i in range(100)])
    assert [len(c["body"]["texts"]) for c in stub.calls] == [96, 4]
    get_settings.cache_clear()


def test_client_config_has_tuned_timeouts_and_env_retry_override(monkeypatch):
    """L0 latency: default botocore config means a stalled embed blocks a
    request up to 60s before the sparse-only fallback can trigger. The
    client passes tuned timeouts + standard/2 retries; AWS_RETRY_MODE /
    AWS_MAX_ATTEMPTS env (bulk-job pacing) still wins when set."""
    import app.bedrock_embed as be

    captured = {}

    class _FakeBoto3:
        @staticmethod
        def client(name, **kw):
            captured.update(kw)
            return object()

    monkeypatch.setitem(__import__("sys").modules, "boto3", _FakeBoto3)
    monkeypatch.delenv("AWS_RETRY_MODE", raising=False)
    monkeypatch.delenv("AWS_MAX_ATTEMPTS", raising=False)
    be._client = None
    be.get_client()
    cfg = captured["config"]
    assert cfg.connect_timeout == 2
    assert cfg.read_timeout == 10
    assert cfg.retries == {"mode": "standard", "max_attempts": 2}

    captured.clear()
    monkeypatch.setenv("AWS_RETRY_MODE", "adaptive")
    monkeypatch.setenv("AWS_MAX_ATTEMPTS", "10")
    be._client = None
    be.get_client()
    assert captured["config"].retries == {"mode": "adaptive", "max_attempts": 10}
    be._client = None


def test_embed_query_lru_caches_repeat_queries(monkeypatch):
    """L0 latency: repeat queries (re-searches, eval loops) skip the
    ~50-130ms Bedrock embed hop. Cache returns a fresh list per call so
    callers can't mutate the cached vector."""
    import app.bedrock_embed as be

    stub = _StubBedrockClient()
    monkeypatch.setattr(be, "get_client", lambda: stub)
    be._embed_query_cached.cache_clear()

    v1 = be.embed_query("repeated query")
    v2 = be.embed_query("repeated query")
    assert v1 == v2
    assert v1 is not v2  # fresh list, not the cached object
    assert len(stub.calls) == 1  # second call served from cache
    be._embed_query_cached.cache_clear()


def test_embed_query_uses_search_query_input_type(monkeypatch):
    import app.bedrock_embed as be

    stub = _StubBedrockClient()
    monkeypatch.setattr(be, "get_client", lambda: stub)

    vec = be.embed_query("株洲完整街道设计指南")

    assert len(vec) == 1536
    assert stub.calls[0]["body"]["input_type"] == "search_query"
    assert stub.calls[0]["body"]["texts"] == ["株洲完整街道设计指南"]


def test_query_embedding_adapter_matches_llamaindex_interface(monkeypatch):
    """PgVectorRetriever calls embed_model.get_query_embedding(str)."""
    import app.bedrock_embed as be

    stub = _StubBedrockClient()
    monkeypatch.setattr(be, "get_client", lambda: stub)

    adapter = be.BedrockCohereQueryEmbedding()
    assert len(adapter.get_query_embedding("some query")) == 1536


def test_model_name_constant():
    import app.bedrock_embed as be

    # document_chunks.embedding_model value (spec §8.1)
    assert be.COHERE_EMBED_MODEL_NAME == "cohere-embed-v4"
    assert be.COHERE_EMBED_DIMENSION == 1536


# --- token pacing ---------------------------------------------------------

def test_embed_tpm_setting_defaults_to_on_demand_bucket(monkeypatch):
    """The pacer's budget must default to the ON-DEMAND bucket (150k), the
    smaller of the two — pacing against the larger cross-region figure would
    still throttle on the default model id."""
    from app.config import Settings

    monkeypatch.delenv("BEDROCK_EMBED_TPM", raising=False)
    settings = Settings(_env_file=None)
    assert settings.bedrock_embed_tpm == 150000


def test_pacer_disabled_at_zero_budget():
    """BEDROCK_EMBED_TPM=0 must not sleep at all (tests, provisioned throughput)."""
    import app.bedrock_embed as be

    pacer = be._TokenPacer(0)
    pacer.record(10_000_000)
    start = __import__("time").monotonic()
    pacer.wait_for(10_000_000)
    assert __import__("time").monotonic() - start < 0.1


def test_pacer_blocks_when_window_is_full(monkeypatch):
    """A full window must make the next batch wait rather than fire — this is
    the ask-hin0 failure: 6 back-to-back batches of ~43k tokens against a
    150k/min bucket."""
    import app.bedrock_embed as be

    now = [0.0]
    slept = []

    def fake_sleep(seconds):
        slept.append(seconds)
        now[0] += seconds          # advance the fake clock, so the loop exits

    monkeypatch.setattr(be.time, "sleep", fake_sleep)
    monkeypatch.setattr(be.time, "monotonic", lambda: now[0])
    pacer = be._TokenPacer(150_000)
    pacer.record(140_000)
    pacer.wait_for(43_000)          # 140k + 43k > 150k -> must wait
    assert slept, "a batch that would overflow the window must sleep"
    assert slept[0] > 0


def test_pacer_allows_batch_that_fits(monkeypatch):
    import app.bedrock_embed as be

    slept = []
    monkeypatch.setattr(be.time, "sleep", lambda s: slept.append(s))
    monkeypatch.setattr(be.time, "monotonic", lambda: 0.0)
    pacer = be._TokenPacer(150_000)
    pacer.record(50_000)
    pacer.wait_for(43_000)          # 50k + 43k < 150k -> no wait
    assert not slept


def test_embed_documents_paces_and_records_real_tokens(monkeypatch):
    """embed_documents must feed the pacer the REAL billed count from the
    response header, not the chars/4 estimate (ask-hin0: 484k chars estimated
    at 121k tokens, actually billed 252,058)."""
    import app.bedrock_embed as be

    class _PacedStub:
        def __init__(self):
            self.calls = []

        def invoke_model(self, modelId, body, **kw):
            payload = json.loads(body)
            self.calls.append(len(payload["texts"]))
            return {
                "body": _StubStream(json.dumps(
                    {"embeddings": {"float": [[0.5] * 1536
                                              for _ in payload["texts"]]}}
                )),
                "ResponseMetadata": {"HTTPHeaders": {
                    "x-amzn-bedrock-input-token-count": "42902"}},
            }

    stub = _PacedStub()
    monkeypatch.setattr(be, "get_client", lambda: stub)
    monkeypatch.setenv("BEDROCK_EMBED_BATCH_SIZE", "96")
    monkeypatch.setenv("BEDROCK_EMBED_TPM", "100000000")   # non-zero: still records
    from app.config import get_settings
    get_settings.cache_clear()
    be._pacer = None

    vectors = be.embed_documents([f"text {i}" for i in range(200)])
    assert len(vectors) == 200
    assert stub.calls == [96, 96, 8]
    # The pacer saw the header value, not an estimate.
    assert be._get_pacer()._window, "real billed tokens must be recorded"
    assert sum(t for _, t in be._get_pacer()._window) == 3 * 42902
    get_settings.cache_clear()
    be._pacer = None


def test_estimate_is_an_upper_bound_for_multilingual_text():
    """The pre-send estimate must not UNDER-count: the billed count only
    arrives after the request, so an underestimate lets the batch exceed the
    TPM window and throttle (the ask-hin0 failure). chars/2 under-counted the
    Hindi document by ~2x; the tokenizer-based estimate must clear it."""
    import app.bedrock_embed as be

    hindi = ("विश्व संसाधन संस्थान जलवायु परिवर्तन और सतत विकास पर रिपोर्ट "
             "प्रकाशित करता है। इसका शोध दुनिया भर में वनों, जल, भोजन और "
             "ऊर्जा प्रणालियों को शामिल करता है।") * 20
    zh = "株洲完整街道设计指南" * 20
    en = "Complete street design guide for Zhuzhou, China. " * 20
    ru = ("Институт мировых ресурсов публикует доклады об изменении климата "
          "и устойчивом развитии.") * 20

    encoder = be._get_encoder()
    assert encoder is not None, "tiktoken must load from the bundled cache"

    for text in (hindi, zh, en, ru):
        actual = len(encoder.encode(text, disallowed_special=()))
        estimate = be._estimate_tokens([text])
        assert estimate >= actual, (
            f"estimate {estimate} must be an upper bound on {actual} tokens")

    # Hindi is the measured case: ~1.9 chars/token, so the old chars/2 bound
    # (len // 2) was ~2x low and let the batch blow the bucket.
    assert be._estimate_tokens([hindi]) > len(hindi) // 2
    assert be._estimate_tokens([zh]) > len(zh) // 2


def test_estimate_falls_back_to_character_bound_without_tiktoken(monkeypatch):
    """A missing tiktoken/cache must degrade to a conservative character
    bound, never raise — an estimate cannot break embedding."""
    import app.bedrock_embed as be

    monkeypatch.setattr(be, "_get_encoder", lambda: None)
    # ASCII: 0.75 tok/char worst case; non-ASCII: 2.5 tok/char (emoji).
    assert be._estimate_tokens(["a" * 100]) == 75
    assert be._estimate_tokens(["🌍" * 10]) == 25
    assert be._estimate_tokens([""]) == 1


def test_embed_one_is_paced_and_recorded(monkeypatch):
    """embed_one (tag/classify) draws from the SAME account TPM quota as
    document embeds, so it must go through the shared pacer — otherwise a
    reclassification burst leaves the window blind and the next document
    batch overflows the bucket."""
    import app.bedrock_embed as be

    class _Stub:
        def invoke_model(self, modelId, body, **kw):
            return {
                "body": _StubStream(json.dumps(
                    {"embeddings": {"float": [[0.5] * 1536]}})),
                "ResponseMetadata": {"HTTPHeaders": {
                    "x-amzn-bedrock-input-token-count": "1234"}},
            }

    monkeypatch.setattr(be, "get_client", lambda: _Stub())
    monkeypatch.setenv("BEDROCK_EMBED_TPM", "150000")
    from app.config import get_settings
    get_settings.cache_clear()
    be._pacer = None

    # Fake clock: a paced call must sleep, and the sleep has to advance time
    # so the wait loop exits instead of spinning on the real clock.
    now = [0.0]
    slept = []

    def fake_sleep(seconds):
        slept.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(be.time, "sleep", fake_sleep)
    monkeypatch.setattr(be.time, "monotonic", lambda: now[0])

    # Fill the window to the cap: a paced call must wait, so this fails if
    # pacing is ever dropped from the embed_one path.
    be._get_pacer().record(150_000)

    be.embed_one("a tag label")

    assert slept, "embed_one must wait on the shared pacer window"
    # The seeded entry aged out during the wait, so the window now holds only
    # the reconciled billed count.
    assert sum(t for _, t in be._get_pacer()._window) == 1234
    get_settings.cache_clear()
    be._pacer = None


def test_embed_query_records_but_never_blocks(monkeypatch):
    """A query embed is tens of tokens against a 150k window: it must be
    recorded (it consumes quota) but must not block a /query behind a bulk
    re-embed sharing the process."""
    import app.bedrock_embed as be

    class _Stub:
        def invoke_model(self, modelId, body, **kw):
            return {
                "body": _StubStream(json.dumps(
                    {"embeddings": {"float": [[0.5] * 1536]}})),
                "ResponseMetadata": {"HTTPHeaders": {
                    "x-amzn-bedrock-input-token-count": "17"}},
            }

    monkeypatch.setattr(be, "get_client", lambda: _Stub())
    monkeypatch.setenv("BEDROCK_EMBED_TPM", "150000")
    from app.config import get_settings
    get_settings.cache_clear()
    be._pacer = None
    be._embed_query_cached.cache_clear()

    # Fake clock so a paced call would sleep in fake time and exit at once.
    now = [0.0]
    slept = []

    def fake_sleep(seconds):
        slept.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(be.time, "sleep", fake_sleep)
    monkeypatch.setattr(be.time, "monotonic", lambda: now[0])

    # Fill the window to the cap: any paced call (estimate >= 1) must wait,
    # so this fails if pace=False is ever dropped from the query path.
    be._get_pacer().record(150_000)

    be.embed_query("a query")

    assert not slept, "query embedding must not block on the bulk window"
    assert sum(t for _, t in be._get_pacer()._window) == 150_000 + 17
    be._embed_query_cached.cache_clear()
    get_settings.cache_clear()
    be._pacer = None


def test_pacer_reserves_atomically_for_concurrent_callers(monkeypatch):
    """Two concurrent callers must not both pass the window check and then
    both send: the estimate is reserved under the same lock that checks the
    window, so the second caller sees the first's reservation and waits.

    The worker runs reclassification in a ThreadPoolExecutor, so without the
    reservation a burst of embed_one calls could overshoot the account bucket
    even though each one individually fit."""
    import app.bedrock_embed as be

    now = [0.0]
    slept = []

    def fake_sleep(seconds):
        slept.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(be.time, "sleep", fake_sleep)
    monkeypatch.setattr(be.time, "monotonic", lambda: now[0])
    pacer = be._TokenPacer(150_000)

    # First caller reserves 100k (fits).
    first = pacer.wait_for(100_000)
    assert first is not None
    assert not slept

    # Second caller wants 100k: 100k + 100k > 150k, so it must wait for the
    # first reservation to age out rather than also passing the check.
    second = pacer.wait_for(100_000)
    assert slept, "the second caller must wait on the first's reservation"
    assert second is not None

    # Reconciling replaces the live reservation's estimate with the billed
    # count (the first one aged out during the wait).
    pacer.reconcile(second, 40_000)
    assert second[1] == 40_000, "reconcile must overwrite the reservation"
    assert sum(t for _, t in pacer._window) == 40_000

    # A non-paced call (reservation None) appends its billed count directly.
    pacer.reconcile(None, 17)
    assert pacer._window[-1][1] == 17


def test_failed_call_releases_its_reservation(monkeypatch):
    """A failed Bedrock call bills nothing, so its reservation must be freed
    rather than held for a minute — otherwise the retry that follows would
    block on a request that never happened."""
    import app.bedrock_embed as be

    class _Boom:
        def invoke_model(self, modelId, body, **kw):
            raise RuntimeError("ThrottlingException")

    monkeypatch.setattr(be, "get_client", lambda: _Boom())
    monkeypatch.setenv("BEDROCK_EMBED_TPM", "150000")
    from app.config import get_settings
    get_settings.cache_clear()
    be._pacer = None

    with pytest.raises(RuntimeError, match="ThrottlingException"):
        be.embed_one("a tag label")

    assert not be._get_pacer()._window, (
        "a failed call must not leave its estimate in the window")
    get_settings.cache_clear()
    be._pacer = None


def test_oversized_batch_is_split_to_fit_the_tpm_budget(monkeypatch):
    """A batch whose estimate exceeds the whole TPM budget must be split
    before sending: the pacer cannot wait out a batch larger than the window
    (with an empty window it sends immediately), so an unsplit 96-text batch
    over 150k tokens would bypass pacing and throttle."""
    import app.bedrock_embed as be

    monkeypatch.setenv("BEDROCK_EMBED_TPM", "100")
    from app.config import get_settings
    get_settings.cache_clear()

    # Each text is ~17 tokens (tiktoken) / ~48 (char fallback); 10 texts is
    # well over the 100 budget, but each single text still fits it — so the
    # split can succeed in BOTH estimate paths.
    texts = ["word " * 13 for _ in range(10)]
    assert be._estimate_tokens(texts) > 100

    batches = be._split_to_budget(texts)
    assert len(batches) > 1, "an over-budget batch must be split"
    assert [t for b in batches for t in b] == texts, "no text may be lost"
    assert all(be._estimate_tokens(b) <= 100 for b in batches), (
        "every sub-batch must fit the budget")
    get_settings.cache_clear()


def test_embed_documents_sends_split_batches(monkeypatch):
    """embed_documents must send the split sub-batches, not one oversized
    call."""
    import app.bedrock_embed as be

    stub = _StubBedrockClient()
    monkeypatch.setattr(be, "get_client", lambda: stub)
    monkeypatch.setenv("BEDROCK_EMBED_TPM", "100")
    monkeypatch.setenv("BEDROCK_EMBED_BATCH_SIZE", "96")
    from app.config import get_settings
    get_settings.cache_clear()
    be._pacer = None

    texts = ["word " * 13 for _ in range(10)]
    vectors = be.embed_documents(texts)

    assert len(vectors) == 10
    assert len(stub.calls) > 1, "the over-budget batch must be split into calls"
    assert sum(len(c["body"]["texts"]) for c in stub.calls) == 10
    get_settings.cache_clear()
    be._pacer = None


def test_a_single_text_over_budget_is_still_sent(monkeypatch):
    """A single text larger than the budget cannot be split further; it must
    still be sent (the pacer's empty-window guard covers it) rather than
    looping forever."""
    import app.bedrock_embed as be

    monkeypatch.setenv("BEDROCK_EMBED_TPM", "10")
    from app.config import get_settings
    get_settings.cache_clear()

    huge = "word " * 1000
    assert be._estimate_tokens([huge]) > 10
    assert be._split_to_budget([huge]) == [[huge]]
    get_settings.cache_clear()
