/** @jest-environment node */
import { NextRequest } from 'next/server'
import { PutObjectCommand } from '@aws-sdk/client-s3'
import { POST as intakeRoute } from '@/app/api/admin/intake/route'
import { intakePutInput } from '@/lib/intake'

jest.mock('@aws-sdk/client-s3', () => ({
  S3Client: jest
    .fn()
    .mockImplementation(() => ({ send: jest.fn().mockResolvedValue({}) })),
  PutObjectCommand: jest
    .fn()
    .mockImplementation((input: unknown) => ({ input })),
}))
jest.mock('@/db/data-source', () => ({ initializeDatabase: jest.fn() }))
jest.mock('@/db/queries/audit', () => ({ writeAudit: jest.fn() }))

beforeAll(() => {
  process.env.ADMIN_API_TOKEN = 'test-admin-token'
  process.env.DOCUMENTS_S3_BUCKET = 'test-bucket'
  delete process.env.INTAKE_LOCAL_DIR
})

beforeEach(() => (PutObjectCommand as unknown as jest.Mock).mockClear())

function req(parseMode?: string) {
  const form = new FormData()
  form.append(
    'files',
    new File(['%PDF-1.7 tiny'], 'a.pdf', { type: 'application/pdf' }),
  )
  if (parseMode) form.append('parseMode', parseMode)
  return new NextRequest('http://localhost/api/admin/intake', {
    method: 'POST',
    body: form,
    headers: { authorization: 'Bearer test-admin-token' },
  })
}

function putInput() {
  return (PutObjectCommand as unknown as jest.Mock).mock.calls[0][0]
}

describe('intake parse mode', () => {
  it('tags the intake object when Parse now is chosen', async () => {
    const res = await intakeRoute(req('immediate'))
    expect(res.status).toBe(200)
    expect(putInput().Metadata).toEqual({ 'parse-mode': 'immediate' })
  })

  it('sends no metadata by default (the worker treats that as nightly)', async () => {
    await intakeRoute(req())
    expect(putInput().Metadata).toBeUndefined()
  })

  it('ignores any other value', async () => {
    await intakeRoute(req('tonight-please'))
    expect(putInput().Metadata).toBeUndefined()
  })

  it('builds the PutObject input', () => {
    const body = new Uint8Array([1])
    expect(intakePutInput('b', 'intake/a.pdf', body, false)).toEqual({
      Bucket: 'b',
      Key: 'intake/a.pdf',
      Body: body,
    })
  })
})
