import json

import pytest
from pydantic import SecretStr

from app.config import Settings
from worker.parsing import batch_client, policy


class Resp:
    def __init__(self, status=200, body=None):
        self.status_code, self._body = status, body

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


@pytest.fixture
def calls(monkeypatch):
    log, replies = [], []

    def request(method, url, headers=None, json=None, params=None, timeout=None):
        log.append({"method": method, "url": url, "json": json, "params": params, "headers": headers})
        r = replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return r
    monkeypatch.setattr(batch_client.requests, "request", request)
    monkeypatch.setattr(batch_client, "get_settings",
                        lambda: Settings(openrouter_api_key=SecretStr("sk-or-test")))
    return log, replies


def test_create_posts_routing_fields_before_requests(calls):
    log, replies = calls
    replies.append(Resp(200, {"id": "b1", "status": "validating"}))
    items = [{"custom_id": "p1", "body": policy.batch_message_params({"type": "url", "url": "u"})}]
    assert batch_client.create("anthropic/claude-sonnet-5.5", items)["id"] == "b1"
    sent = log[0]
    assert (sent["method"], sent["url"]) == ("POST", batch_client.API)
    assert list(sent["json"]) == ["endpoint", "model", "provider", "completion_window", "requests"]
    assert json.dumps(sent["json"]).index('"provider"') < json.dumps(sent["json"]).index('"requests"')
    assert sent["json"]["endpoint"] == "/v1/messages" and sent["json"]["provider"] == policy.PROVIDER
    assert sent["headers"]["Authorization"] == "Bearer sk-or-test"


def test_a_rejection_says_why(calls):
    log, replies = calls
    replies.append(Resp(400, {"error": {"message": "bad item"}}))
    with pytest.raises(batch_client.BatchAPIError, match="bad item") as exc:
        batch_client.create("r", [])
    assert exc.value.status == 400


def test_a_402_carries_its_status(calls):
    log, replies = calls
    replies.append(Resp(402, {"error": {"message": "This batch is estimated to cost $69.58"}}))
    with pytest.raises(batch_client.BatchAPIError, match="estimated to cost") as exc:
        batch_client.create("r", [])
    assert exc.value.status == 402


def test_a_network_error_has_no_status(calls):
    log, replies = calls
    replies.append(batch_client.requests.ConnectionError("reset"))
    with pytest.raises(batch_client.BatchAPIError) as exc:
        batch_client.create("r", [])
    assert exc.value.status is None


@pytest.mark.parametrize("reply", [Resp(503, {}), Resp(429, {}), Resp(200, None),
                                   batch_client.requests.ConnectionError("reset")])
def test_every_failure_is_a_batch_api_error(calls, reply):
    log, replies = calls
    replies.append(reply)
    with pytest.raises(batch_client.BatchAPIError):
        batch_client.create("r", [])


def test_results_follow_has_more_and_next_cursor(calls):
    log, replies = calls
    replies += [Resp(200, {"object": "list", "data": [{"custom_id": "a"}],
                           "has_more": True, "next_cursor": "c2"}),
                Resp(200, {"object": "list", "data": [{"custom_id": "b"}],
                           "has_more": False, "next_cursor": None})]
    assert [i["custom_id"] for i in batch_client.results("b1")] == ["a", "b"]
    assert log[0]["params"] is None
    assert log[1]["params"] == {"cursor": "c2"}


def test_results_follow_a_next_cursor_without_has_more(calls):
    log, replies = calls
    replies += [Resp(200, {"data": [{"custom_id": "a"}], "next_cursor": "c2"}),
                Resp(200, {"data": [{"custom_id": "b"}]})]
    assert [i["custom_id"] for i in batch_client.results("b1")] == ["a", "b"]
    assert log[1]["params"] == {"cursor": "c2"}


def test_results_continue_past_an_empty_page_that_has_a_cursor(calls):
    log, replies = calls
    replies += [Resp(200, {"object": "list", "data": [], "has_more": True, "next_cursor": "c2"}),
                Resp(200, {"object": "list", "data": [{"custom_id": "b"}], "has_more": False,
                           "next_cursor": None})]
    assert [i["custom_id"] for i in batch_client.results("b1")] == ["b"]
    assert log[1]["params"] == {"cursor": "c2"}


def test_results_raise_when_has_more_has_no_cursor(calls):
    """Truncating the result set silently loses pages; say so instead."""
    log, replies = calls
    replies.append(Resp(200, {"object": "list", "data": [{"custom_id": "a"}],
                              "has_more": True, "next_cursor": None}))
    with pytest.raises(batch_client.BatchAPIError, match="next_cursor"):
        list(batch_client.results("b1"))


def test_results_accept_a_bare_list(calls):
    log, replies = calls
    replies.append(Resp(200, [{"custom_id": "a"}]))
    assert [i["custom_id"] for i in batch_client.results("b1")] == ["a"]
