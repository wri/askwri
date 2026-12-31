"""Unit tests for worker/parsing/notify.py (SNS parse-batch failure alerts)."""
import pytest

from app.config import Settings
from worker.parsing import notify


class FakeSns:
    def __init__(self):
        self.clients = []
        self.published = []

    def publish(self, **kw):
        self.published.append(kw)
        return {"MessageId": "m1"}


@pytest.fixture
def sns(monkeypatch):
    fake = FakeSns()
    import boto3

    def client(service, **kwargs):
        fake.clients.append((service, kwargs))
        return fake
    monkeypatch.setattr(boto3, "client", client)
    return fake


def _settings(monkeypatch, **kw):
    s = Settings(**kw)
    monkeypatch.setattr(notify, "get_settings", lambda: s)
    return s


def test_no_topic_arn_is_a_noop(monkeypatch, sns):
    _settings(monkeypatch, sns_admin_topic_arn="")
    notify.notify_batch_failure(succeeded_documents=0, retry_next_night_documents=5,
                                other_failure_documents=0, failed_pages=20, reason="402")
    assert sns.published == []


def test_no_failures_is_a_noop(monkeypatch, sns):
    _settings(monkeypatch, sns_admin_topic_arn="arn:aws:sns:us-east-2:1:ASKWRI_Admins")
    notify.notify_batch_failure(succeeded_documents=10, retry_next_night_documents=0,
                                other_failure_documents=0, failed_pages=0, reason="")
    assert sns.published == []


def test_publishes_counts_and_breakdown(monkeypatch, sns):
    _settings(monkeypatch, sns_admin_topic_arn="arn:aws:sns:us-east-2:1:ASKWRI_Admins",
              environment="production")
    notify.notify_batch_failure(succeeded_documents=7, retry_next_night_documents=3,
                                other_failure_documents=2, failed_pages=19, reason="HTTP 402")
    (msg,) = sns.published
    assert sns.clients == [("sns", {"region_name": "us-east-2"})]
    assert msg["TopicArn"] == "arn:aws:sns:us-east-2:1:ASKWRI_Admins"
    assert "production" in msg["Subject"]
    body = msg["Message"]
    assert "Succeeded documents: 7" in body
    assert "Failed documents: 5" in body
    assert "Retried next night: 3" in body
    assert "Other recovery paths: 2" in body
    assert "Affected pages: 19" in body
    assert "HTTP 402" in body


def test_retrying_documents_are_reported_separately(monkeypatch, sns):
    """A transient poll error leaves pages in the batch: it is reported as
    still-retrying, not as documents sent to another recovery path."""
    _settings(monkeypatch, sns_admin_topic_arn="arn:aws:sns:us-east-2:1:ASKWRI_Admins")
    notify.notify_batch_failure(succeeded_documents=0, retry_next_night_documents=0,
                                other_failure_documents=0, retrying_documents=4,
                                failed_pages=9, reason="collection error: HTTP 502")
    (msg,) = sns.published
    body = msg["Message"]
    assert "Failed documents: 0" in body
    assert "Other recovery paths: 0" in body
    assert "Still retrying (no pages left the batch): 4" in body


def test_stalled_documents_are_reported_separately(monkeypatch, sns):
    """Documents parked with every page already returned are stalled, not
    retrying: the alert must not send on-call hunting for an open batch."""
    _settings(monkeypatch, sns_admin_topic_arn="arn:aws:sns:us-east-2:1:ASKWRI_Admins")
    notify.notify_batch_failure(succeeded_documents=0, retry_next_night_documents=0,
                                other_failure_documents=0, stalled_documents=3,
                                failed_pages=7, reason="no later night will batch them")
    (msg,) = sns.published
    body = msg["Message"]
    assert "Failed documents: 0" in body
    assert "Still retrying (no pages left the batch): 0" in body
    assert "Stalled (all pages returned, nothing pending): 3" in body


def test_messages_are_labelled_with_the_batch_date(monkeypatch, sns):
    _settings(monkeypatch, sns_admin_topic_arn="arn:aws:sns:us-east-2:1:ASKWRI_Admins")
    notify.notify_batch_night(processed_documents=1, processed_pages=2,
                              pending_documents=0, pending_pages=0,
                              eastern_date="2026-12-28")
    (msg,) = sns.published
    assert "Batch date: 2026-12-28" in msg["Message"]


def test_failure_messages_are_labelled_with_the_batch_date(monkeypatch, sns):
    _settings(monkeypatch, sns_admin_topic_arn="arn:aws:sns:us-east-2:1:ASKWRI_Admins")
    notify.notify_batch_failure(succeeded_documents=0, retry_next_night_documents=1,
                                other_failure_documents=0, failed_pages=2, reason="x",
                                eastern_date="2026-12-28")
    (msg,) = sns.published
    assert "Batch date: 2026-12-28" in msg["Message"]


def test_processed_and_pending_counts_are_reported_when_nonzero(monkeypatch, sns):
    _settings(monkeypatch, sns_admin_topic_arn="arn:aws:sns:us-east-2:1:ASKWRI_Admins")
    notify.notify_batch_failure(succeeded_documents=3, retry_next_night_documents=0,
                                other_failure_documents=1, failed_pages=2, reason="x",
                                processed_documents=4, processed_pages=500,
                                pending_documents=91, pending_pages=3785)
    (msg,) = sns.published
    body = msg["Message"]
    assert "Processed this night: 4 documents, 500 pages" in body
    assert "Pending for a later night: 91 documents, 3785 pages" in body


def test_processed_and_pending_lines_are_omitted_when_zero(monkeypatch, sns):
    _settings(monkeypatch, sns_admin_topic_arn="arn:aws:sns:us-east-2:1:ASKWRI_Admins")
    notify.notify_batch_failure(succeeded_documents=0, retry_next_night_documents=1,
                                other_failure_documents=0, failed_pages=2, reason="x")
    (msg,) = sns.published
    body = msg["Message"]
    assert "Processed this night" not in body
    assert "Pending for a later night" not in body


def test_night_summary_reports_processed_and_pending(monkeypatch, sns):
    _settings(monkeypatch, sns_admin_topic_arn="arn:aws:sns:us-east-2:1:ASKWRI_Admins",
              environment="production")
    notify.notify_batch_night(processed_documents=14, processed_pages=500,
                              pending_documents=91, pending_pages=3785)
    (msg,) = sns.published
    assert "production" in msg["Subject"]
    body = msg["Message"]
    assert "Processed this night: 14 documents, 500 pages" in body
    assert "Pending for a later night: 91 documents, 3785 pages" in body
    assert "Batch date:" not in body


def test_night_summary_is_a_noop_when_nothing_to_report(monkeypatch, sns):
    _settings(monkeypatch, sns_admin_topic_arn="arn:aws:sns:us-east-2:1:ASKWRI_Admins")
    notify.notify_batch_night(processed_documents=0, processed_pages=0,
                              pending_documents=0, pending_pages=0)
    assert sns.published == []


def test_publish_failure_never_raises(monkeypatch):
    _settings(monkeypatch, sns_admin_topic_arn="arn:aws:sns:us-east-2:1:ASKWRI_Admins")
    import boto3

    def boom(*a, **k):
        raise RuntimeError("sns down")
    monkeypatch.setattr(boto3, "client", boom)
    # Must not raise: a notification failure cannot break the batch loop.
    notify.notify_batch_failure(succeeded_documents=0, retry_next_night_documents=1,
                                other_failure_documents=0, failed_pages=3, reason="x")
