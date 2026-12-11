"""Single-page files between the split, the nightly batch and recovery.

S3 under parse_pages_s3_prefix when DOCUMENTS_S3_BUCKET is set (deployed, and
MinIO locally); otherwise CACHE_DIR/parse-pages (tests, legacy local). Keyed
by the source file's content hash, so the same bytes never split twice.
Deleted once the document's text is stitched (worker/stages/parse.py).
"""
from pathlib import Path

from app.config import get_settings


def key_for(content_hash: str, page_number: int) -> str:
    return f"{get_settings().parse_pages_s3_prefix}{content_hash}/p{page_number:05d}.pdf"


def _local(key: str) -> Path:
    return Path(get_settings().cache_dir) / "parse-pages" / key


def _s3():
    # app.s3_client, not boto3.client: local dev runs this in the same process
    # as Bedrock, which needs REAL AWS credentials exported in the shell. A bare
    # boto3.client("s3") would sign MinIO requests with those real keys and fail
    # InvalidAccessKeyId. The factory prefers S3_* (MinIO) when both are set.
    from app.s3_client import s3_client
    return s3_client()


def put(key: str, data: bytes) -> None:
    bucket = get_settings().documents_s3_bucket
    if bucket:
        _s3().put_object(Bucket=bucket, Key=key, Body=data, ContentType="application/pdf")
        return
    path = _local(key)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def get(key: str) -> bytes:
    bucket = get_settings().documents_s3_bucket
    if bucket:
        return _s3().get_object(Bucket=bucket, Key=key)["Body"].read()
    return _local(key).read_bytes()


def url(key: str) -> str:
    """Presigned GET link for a batch item (fetched when the batch runs)."""
    s = get_settings()
    if not s.documents_s3_bucket:
        raise RuntimeError("batch file URLs need DOCUMENTS_S3_BUCKET")
    return _s3().generate_presigned_url("get_object", Params={"Bucket": s.documents_s3_bucket, "Key": key},
                                        ExpiresIn=s.parse_page_url_ttl_s)


def delete(keys: list[str]) -> None:
    if not keys:
        return
    bucket = get_settings().documents_s3_bucket
    if bucket:
        s3 = _s3()
        for i in range(0, len(keys), 1000):   # DeleteObjects takes at most 1000 keys
            s3.delete_objects(Bucket=bucket, Delete={"Objects": [{"Key": k} for k in keys[i:i + 1000]],
                                                     "Quiet": True})
        return
    for key in keys:
        _local(key).unlink(missing_ok=True)
