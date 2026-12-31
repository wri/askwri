"""Admin notifications for parse-batch failures (AWS SNS).

Publishes a summary to the ASKWRI_Admins topic when a nightly batch leaves
pages unprocessed because of an OpenRouter failure, and a nightly summary of
what was processed vs what is still pending. No-op when SNS_ADMIN_TOPIC_ARN is
unset (local dev, tests) or when there is nothing to report. Never raises: a
notification failure must not break the batch loop.
"""
import logging

from app.config import get_settings

logger = logging.getLogger(__name__)


def _publish(subject: str, message: str) -> None:
    settings = get_settings()
    topic_arn = settings.sns_admin_topic_arn
    if not topic_arn:
        return
    try:
        import boto3
        arn_parts = topic_arn.split(":", 5)
        if len(arn_parts) != 6 or arn_parts[0:2] != ["arn", "aws"] or arn_parts[2] != "sns":
            raise ValueError("SNS_ADMIN_TOPIC_ARN is not an SNS ARN")
        region = arn_parts[3]
        boto3.client("sns", region_name=region).publish(
            TopicArn=topic_arn, Subject=subject, Message=message)
    except Exception:  # noqa: BLE001
        logger.exception("failed to publish parse-batch notification to %s", topic_arn)


def _night_lines(processed_documents: int, processed_pages: int,
                 pending_documents: int, pending_pages: int) -> str:
    """The processed/pending lines, only when there is something to say."""
    lines = []
    if processed_documents or processed_pages:
        lines.append(f"Processed this night: {processed_documents} documents, {processed_pages} pages")
    if pending_documents or pending_pages:
        lines.append(f"Pending for a later night: {pending_documents} documents, {pending_pages} pages")
    return ("\n".join(lines) + "\n") if lines else ""


def _date_line(eastern_date: str | None) -> str:
    """Label the message with the batch's Eastern date so a late collection
    cannot be mistaken for the current night."""
    return f"Batch date: {eastern_date}\n" if eastern_date else ""


def notify_batch_failure(*, succeeded_documents: int, retry_next_night_documents: int,
                         other_failure_documents: int, failed_pages: int, reason: str,
                         retrying_documents: int = 0, stalled_documents: int = 0,
                         processed_documents: int = 0, processed_pages: int = 0,
                         pending_documents: int = 0, pending_pages: int = 0,
                         eastern_date: str | None = None) -> None:
    """Publish a parse-batch failure summary to the admin SNS topic.

    succeeded_documents: documents whose submitted pages all returned.
    retry_next_night_documents: documents parked for the next night (HTTP 402).
    other_failure_documents: documents sent to another recovery path.
    retrying_documents: documents still in the batch, retried on the next poll
        (a transient collection error; no page has left the batch).
    stalled_documents: documents parked with every page already returned and
        nothing pending or submitted, so no later night will ever batch them.
    failed_pages: number of affected pages for operational context.
    reason: short description of what went wrong.
    processed_documents/processed_pages: what this night's batch handled.
    pending_documents/pending_pages: what is still waiting for a later night.
    eastern_date: the batch's Eastern date, shown so a late collection is not
        mistaken for the current night.
    """
    failed = retry_next_night_documents + other_failure_documents
    if failed == 0 and retrying_documents == 0 and stalled_documents == 0:
        return
    settings = get_settings()
    env = settings.environment
    subject = f"AskWRI parse batch failures ({env})"
    message = (
        f"Parse batch failures in {env}.\n\n"
        + _date_line(eastern_date)
        + f"Succeeded documents: {succeeded_documents}\n"
        f"Failed documents: {failed}\n"
        f"  - Retried next night: {retry_next_night_documents}\n"
        f"  - Other recovery paths: {other_failure_documents}\n"
        f"  - Still retrying (no pages left the batch): {retrying_documents}\n"
        f"  - Stalled (all pages returned, nothing pending): {stalled_documents}\n"
        f"Affected pages: {failed_pages}\n"
        + _night_lines(processed_documents, processed_pages, pending_documents, pending_pages)
        + f"\nReason: {reason}"
    )
    _publish(subject, message)


def notify_batch_night(*, processed_documents: int, processed_pages: int,
                       pending_documents: int, pending_pages: int,
                       eastern_date: str | None = None) -> None:
    """Publish a nightly parse-batch summary (processed vs pending).

    Sent when a batch is collected (or a night is empty) and there is
    something to report. No-op when both counts are zero. The batch's Eastern
    date is included so a late collection is not mistaken for the current
    night.
    """
    if not (processed_documents or processed_pages or pending_documents or pending_pages):
        return
    settings = get_settings()
    env = settings.environment
    subject = f"AskWRI parse batch night ({env})"
    message = (
        f"Parse batch night in {env}.\n\n"
        + _date_line(eastern_date)
        + _night_lines(processed_documents, processed_pages, pending_documents, pending_pages)
    )
    _publish(subject, message)
