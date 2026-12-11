"""app/s3_client.py: S3 identity is separable from the ambient AWS identity.

Local dev runs ONE worker process that needs MinIO credentials for S3 and real
AWS credentials for Bedrock. boto3 resolves both from AWS_*, so exporting real
keys (required for Bedrock) made every MinIO call fail InvalidAccessKeyId.
S3_* lets the S3 client carry the MinIO identity explicitly.
"""
import boto3
import pytest

from app.s3_client import s3_client


@pytest.fixture
def captured(monkeypatch):
    """Intercept boto3.client and record the kwargs it was called with."""
    calls = []

    def fake_client(*args, **kwargs):
        calls.append((args, kwargs))
        return object()

    monkeypatch.setattr(boto3, "client", fake_client)
    return calls


def test_uses_s3_credentials_when_both_set(monkeypatch, captured):
    monkeypatch.setenv("S3_ACCESS_KEY_ID", "local-askwri")
    monkeypatch.setenv("S3_SECRET_ACCESS_KEY", "local-askwri-secret")
    # Real AWS creds exported for Bedrock must NOT win for S3.
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAREAL")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "real-secret")

    s3_client()

    assert captured == [
        (("s3",), {
            "aws_access_key_id": "local-askwri",
            "aws_secret_access_key": "local-askwri-secret",
        })
    ]


def test_falls_back_to_default_chain_when_unset(monkeypatch, captured):
    """Deployed ECS: no S3_* -> empty kwargs -> task role via the default chain."""
    monkeypatch.delenv("S3_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("S3_SECRET_ACCESS_KEY", raising=False)

    s3_client()

    assert captured == [(("s3",), {})]


def test_half_configured_pair_is_ignored(monkeypatch, captured):
    """A lone S3_ACCESS_KEY_ID must not produce a client with no secret."""
    monkeypatch.setenv("S3_ACCESS_KEY_ID", "local-askwri")
    monkeypatch.delenv("S3_SECRET_ACCESS_KEY", raising=False)

    s3_client()

    assert captured == [(("s3",), {})]
