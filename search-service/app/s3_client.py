"""S3 client factory: MinIO (local dev) vs real S3 (deployed).

Local dev needs MinIO credentials while the SAME process also needs real AWS
credentials for Bedrock. boto3 resolves both from the same AWS_* env vars, so
exporting real keys in the shell (required for Bedrock) breaks every S3 call
against MinIO with `InvalidAccessKeyId` — the real key is signed against the
local endpoint. `AWS_ENDPOINT_URL` selects the endpoint but not the identity.

`S3_ACCESS_KEY_ID` / `S3_SECRET_ACCESS_KEY` let the S3 client carry MinIO
credentials explicitly, independent of the ambient AWS_* credentials Bedrock
uses. Both must be set; a half-configured pair is ignored, which falls back to
boto3's default chain (the ambient AWS_* keys, or the task role when deployed).
That fallback is the pre-existing behaviour, not a guarantee: a lone
`S3_ACCESS_KEY_ID` is a configuration error, and the resulting client signs
with whatever the default chain resolves.

Unset (deployed ECS): no explicit credentials -> boto3's default chain (task
role), and `AWS_ENDPOINT_URL` is unset too, so this is plain S3.
"""
import os


def s3_client():
    """An S3 client that prefers explicit S3_* credentials over AWS_* ones.

    Calls `boto3.client` through the module (not a from-import) so tests that
    monkeypatch `boto3.client` still intercept it.
    """
    import boto3

    kwargs = {}
    access_key = os.getenv("S3_ACCESS_KEY_ID")
    secret_key = os.getenv("S3_SECRET_ACCESS_KEY")
    if access_key and secret_key:
        kwargs["aws_access_key_id"] = access_key
        kwargs["aws_secret_access_key"] = secret_key
    return boto3.client("s3", **kwargs)
