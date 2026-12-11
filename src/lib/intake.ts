/**
 * PutObject input for one admin upload into the intake prefix.
 *
 * `immediate` adds the object metadata `parse-mode: immediate` (sent as the
 * x-amz-meta-parse-mode header). The worker's intake sweep reads it and
 * parses the document at once (search-service/worker/intake_s3.py). Without
 * it the document waits for the nightly parse batch (midnight US Eastern).
 */
export function intakePutInput(
  bucket: string,
  key: string,
  body: Uint8Array,
  immediate: boolean,
) {
  return {
    Bucket: bucket,
    Key: key,
    Body: body,
    ...(immediate ? { Metadata: { 'parse-mode': 'immediate' } } : {}),
  }
}
