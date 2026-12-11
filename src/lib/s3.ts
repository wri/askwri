import type { S3ClientConfig } from '@aws-sdk/client-s3'

// Local dev (MinIO): AWS_ENDPOINT_URL points every S3 client at the local
// endpoint, and path-style addressing is required there — virtual-host style
// would try to resolve `<bucket>.localhost`. Unset (production ECS): empty
// config, SDK defaults (task-role credentials, real S3). SDK v3 has no env
// var for forcePathStyle, hence this helper instead of plain `new S3Client({})`.
//
// S3_ACCESS_KEY_ID / S3_SECRET_ACCESS_KEY carry the MinIO identity explicitly,
// mirroring search-service/app/s3_client.py. Local dev exports REAL AWS
// credentials for Bedrock in the same shell, and the SDK's default chain would
// sign MinIO requests with those and fail InvalidAccessKeyId. Both must be set;
// a half-configured pair is ignored and falls back to the default chain.
export function s3ClientConfig(): S3ClientConfig {
  const config: S3ClientConfig = {}
  const endpoint = process.env.AWS_ENDPOINT_URL
  if (endpoint) {
    config.endpoint = endpoint
    config.forcePathStyle = true
  }
  const accessKeyId = process.env.S3_ACCESS_KEY_ID
  const secretAccessKey = process.env.S3_SECRET_ACCESS_KEY
  if (accessKeyId && secretAccessKey) {
    config.credentials = { accessKeyId, secretAccessKey }
  }
  return config
}
