import { s3ClientConfig } from '@/lib/s3'

describe('s3ClientConfig', () => {
  const original = process.env.AWS_ENDPOINT_URL
  const originalKey = process.env.S3_ACCESS_KEY_ID
  const originalSecret = process.env.S3_SECRET_ACCESS_KEY

  afterEach(() => {
    if (original === undefined) delete process.env.AWS_ENDPOINT_URL
    else process.env.AWS_ENDPOINT_URL = original
    if (originalKey === undefined) delete process.env.S3_ACCESS_KEY_ID
    else process.env.S3_ACCESS_KEY_ID = originalKey
    if (originalSecret === undefined) delete process.env.S3_SECRET_ACCESS_KEY
    else process.env.S3_SECRET_ACCESS_KEY = originalSecret
  })

  it('returns empty config when AWS_ENDPOINT_URL is unset (production)', () => {
    delete process.env.AWS_ENDPOINT_URL
    delete process.env.S3_ACCESS_KEY_ID
    delete process.env.S3_SECRET_ACCESS_KEY
    expect(s3ClientConfig()).toEqual({})
  })

  it('returns endpoint + forcePathStyle when AWS_ENDPOINT_URL is set (MinIO)', () => {
    process.env.AWS_ENDPOINT_URL = 'http://localhost:9000'
    delete process.env.S3_ACCESS_KEY_ID
    delete process.env.S3_SECRET_ACCESS_KEY
    expect(s3ClientConfig()).toEqual({
      endpoint: 'http://localhost:9000',
      forcePathStyle: true,
    })
  })

  it('carries the S3_* MinIO identity so real AWS creds do not sign MinIO calls', () => {
    process.env.AWS_ENDPOINT_URL = 'http://localhost:9002'
    process.env.S3_ACCESS_KEY_ID = 'local-askwri'
    process.env.S3_SECRET_ACCESS_KEY = 'local-askwri-secret'
    expect(s3ClientConfig()).toEqual({
      endpoint: 'http://localhost:9002',
      forcePathStyle: true,
      credentials: {
        accessKeyId: 'local-askwri',
        secretAccessKey: 'local-askwri-secret',
      },
    })
  })

  it('ignores a half-configured S3_* pair and falls back to the default chain', () => {
    delete process.env.AWS_ENDPOINT_URL
    process.env.S3_ACCESS_KEY_ID = 'local-askwri'
    delete process.env.S3_SECRET_ACCESS_KEY
    expect(s3ClientConfig()).toEqual({})
  })
})
