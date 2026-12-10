from scripts import probe_parse_batch as probe


def test_page_numbers_are_one_based():
    import pytest
    with pytest.raises(SystemExit):
        probe._page("does-not-exist.pdf", 0)


def test_repetition_score_finds_a_looping_tail():
    looping = "intro line\n" + "| 1 | 2 | 3 |\n" * 400
    assert probe.repetition(looping) > 0.8
    assert probe.repetition("\n".join(f"line {i}" for i in range(400))) < 0.1


def test_batch_body_puts_routing_before_requests():
    body = probe.batch_body("anthropic/claude-sonnet-5.5", [{"custom_id": "a", "body": {}}])
    assert list(body) == ["endpoint", "model", "provider", "completion_window", "requests"]
    assert body["endpoint"] == "/v1/messages"
    assert body["provider"] == {"only": ["anthropic"], "allow_fallbacks": False}


def test_item_uses_the_policy_prompt_budget_and_effort():
    from worker.parsing import policy
    item = probe.item("x", {"type": "url", "url": "https://example/p.pdf"})
    content = item["body"]["messages"][0]["content"]
    assert content[0] == {"type": "document", "source": {"type": "url", "url": "https://example/p.pdf"}}
    assert content[1] == {"type": "text", "text": policy.PROMPT}
    assert item["body"]["max_tokens"] == policy.MAX_TOKENS
    assert item["body"]["output_config"] == {"effort": policy.EFFORT}
