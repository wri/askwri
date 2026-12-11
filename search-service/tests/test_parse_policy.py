"""The parse policy is the single source of what a page becomes.

POLICY_VERSION is stamped on every row the parser writes, so it must change
whenever emitted text can change. Otherwise two different policies share one
stamp and the corpus's provenance lies.
"""
from worker.parsing import policy

# One entry per released policy version. When this fails because you changed
# the policy: bump POLICY_VERSION and add the new fingerprint here. A bump does
# not re-parse stored text; re-parsing is deliberate (reingest_all --reparse).
PINNED = {
    "p1": "348e28b12f4e5cac",
    "p2": "3c6bf9359a57d298",
    # p3: dropped data_collection="deny" (it excluded Anthropic on the WRI account)
    "p3": "d16edc7b878f6f51",
    # p4: page ladder (retry budget, image path)
    "p4": "027a2fc7604737e0",
}

PDF = b"%PDF-1.4 tiny"


def test_policy_fingerprint_is_pinned_for_this_version():
    assert policy.fingerprint() == PINNED[policy.POLICY_VERSION], (
        "The parse policy changed without a POLICY_VERSION bump."
    )


def test_body_carries_prompt_budget_effort_and_no_sampling_or_thinking():
    o = policy.openrouter_body("anthropic/claude-sonnet-5.5", PDF)
    text = [p for p in o["messages"][0]["content"] if p["type"] == "text"][0]["text"]
    assert text == policy.PROMPT
    assert o["max_tokens"] == policy.MAX_TOKENS
    assert o["reasoning"] == {"effort": policy.EFFORT}
    # temperature is a 400 on Sonnet 5.5; omitting thinking = adaptive (evaluated config)
    assert "temperature" not in o and "thinking" not in o


def test_both_transports_send_the_same_prompt_budget_and_effort():
    """The batch rebuild (Anthropic API) and the worker (OpenRouter) must ask
    for the same thing, or batch-written rows would not match what the worker
    produces for new documents."""
    o = policy.openrouter_body("anthropic/claude-sonnet-5.5", PDF)
    a = policy.anthropic_params("claude-sonnet-5-5", PDF)
    a_text = [p for p in a["messages"][0]["content"] if p["type"] == "text"][0]["text"]
    assert a_text == policy.PROMPT
    assert a["max_tokens"] == o["max_tokens"] == policy.MAX_TOKENS
    assert a["output_config"] == {"effort": policy.EFFORT}
    assert "temperature" not in a and "thinking" not in a and "fallbacks" not in a
    assert [p["type"] for p in a["messages"][0]["content"]] == ["document", "text"]


def test_pinned_to_anthropic_with_native_pdf_and_document_first():
    o = policy.openrouter_body("anthropic/claude-sonnet-5.5", PDF)
    assert o["provider"] == {"only": ["anthropic"], "allow_fallbacks": False}
    assert o["plugins"] == [{"id": "file-parser", "pdf": {"engine": "native"}}]
    assert [p["type"] for p in o["messages"][0]["content"]] == ["file", "text"]


def test_normalize_strips_only_a_wrapping_fence():
    assert policy.normalize("```markdown\n# T\n\nbody\n```") == "# T\n\nbody"
    inner = "# T\n\n```\ncode on the page\n```\n\nafter"
    assert policy.normalize(inner) == inner
    assert policy.normalize("  text \n") == "text"


def test_page_problem():
    assert policy.page_problem("ok", "stop", 5000) is None
    assert policy.page_problem("", "stop", 0) is None
    assert "did not finish" in policy.page_problem("half", "length", 900)
    assert "refusal" in policy.page_problem("", "refusal", 900)
    assert "empty output" in policy.page_problem("", "stop", 900)


def test_html_table_detection():
    assert policy.has_html_table("<TABLE><tr><td>1</td></tr></TABLE>")
    assert not policy.has_html_table("| a | b |\n|---|---|\n| 1 | 2 |")


JPEG = b"\xff\xd8\xff fake jpeg"


def test_retry_budget_is_larger_and_slower_than_the_first_try():
    assert policy.LENGTH_RETRY_MAX_TOKENS > policy.MAX_TOKENS
    assert policy.LENGTH_RETRY_TIMEOUT_S > 300


def test_pdf_body_takes_a_budget():
    o = policy.openrouter_body("anthropic/claude-sonnet-5.5", PDF, max_tokens=policy.LENGTH_RETRY_MAX_TOKENS)
    assert o["max_tokens"] == policy.LENGTH_RETRY_MAX_TOKENS
    assert policy.openrouter_body("anthropic/claude-sonnet-5.5", PDF)["max_tokens"] == policy.MAX_TOKENS


def test_image_body_same_policy_no_pdf_plugin():
    o = policy.openrouter_image_body("anthropic/claude-sonnet-5.5", JPEG)
    content = o["messages"][0]["content"]
    assert [p["type"] for p in content] == ["image_url", "text"]
    assert content[0]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert content[1]["text"] == policy.PROMPT
    assert o["provider"] == policy.PROVIDER and o["reasoning"] == {"effort": policy.EFFORT}
    assert "plugins" not in o


def test_batch_params_match_the_real_time_policy():
    src = {"type": "url", "url": "https://example/p.pdf"}
    b = policy.batch_message_params(src)
    o = policy.openrouter_body("anthropic/claude-sonnet-5.5", PDF)
    assert b["max_tokens"] == o["max_tokens"] == policy.MAX_TOKENS
    assert b["output_config"] == {"effort": policy.EFFORT}
    assert b["messages"][0]["content"] == [{"type": "document", "source": src},
                                           {"type": "text", "text": policy.PROMPT}]
    assert "model" not in b and "temperature" not in b and "thinking" not in b


def test_ladder_constants_are_fingerprinted(monkeypatch):
    before = policy.fingerprint()
    for name, value in [("LENGTH_RETRY_MAX_TOKENS", 1), ("IMAGE_LONG_EDGE_PX", 1),
                        ("IMAGE_MAX_BYTES", 1)]:
        monkeypatch.setattr(policy, name, value)
        assert policy.fingerprint() != before, name
        monkeypatch.undo()
