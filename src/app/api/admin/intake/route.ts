import { NextRequest, NextResponse } from 'next/server'
import { PutObjectCommand, S3Client } from '@aws-sdk/client-s3'
import { writeFile, mkdir } from 'fs/promises'
import { join, basename } from 'path'
import { requireIdentity, auditActor } from '../../../../lib/auth/identity'
import { internalError } from '../../../../lib/api-error'
import { s3ClientConfig } from '../../../../lib/s3'
import { intakePutInput } from '../../../../lib/intake'
import { initializeDatabase } from '../../../../db/data-source'
import { writeAudit } from '../../../../db/queries/audit'

export const runtime = 'nodejs'
export const dynamic = 'force-dynamic'

const MAX_FILES = 20
// 100MB. The parser no longer limits document size: it sends one page per
// request (search-service/worker/parsing/), refusing only a single page over
// ~22MB. This cap exists because this route buffers the whole upload in memory.
//
// This route is EXCLUDED from the proxy matcher (src/proxy.ts), so
// next.config.js experimental.proxyClientMaxBodySize does NOT apply here and
// no longer has to stay above this cap. It used to: the proxy's body tee
// truncated anything larger, which is what made >10MB uploads fail as garbled
// multipart / generic 500 (issue #310). The exclusion removed both the
// truncation and the two in-memory copies that OOM-killed the 512MB qa task.
// MAX_REQUEST_BYTES below is what bounds the body now.
//
// A local INTAKE_LOCAL_DIR drop cannot carry the parse mode; it is always
// nightly (and nightly is real time while PARSE_BATCH_ENABLED is off, as it is
// locally by default).
//
const MAX_FILE_BYTES = 100 * 1024 * 1024
// Content-Length ceiling for one request. The client sends one file per
// request, so this is MAX_FILE_BYTES plus room for multipart framing
// (boundaries, headers, the filename) rather than a multiple of it.
const MAX_REQUEST_BYTES = MAX_FILE_BYTES + 5 * 1024 * 1024
const PDF_MAGIC = [0x25, 0x50, 0x44, 0x46, 0x2d] // "%PDF-"

export async function POST(req: NextRequest) {
  const { identity, response } = await requireIdentity(req)
  if (response) return response
  try {
    // Reject on Content-Length BEFORE formData(), which materializes every
    // part in memory at once. The per-file MAX_FILE_BYTES check below cannot
    // do this job: a multipart part has no size until it has been fully
    // received, so by the time file.size is readable the allocation already
    // happened. This is the only bound left in front of that allocation —
    // intake is excluded from the proxy matcher, so Next's body tee (and with
    // it proxyClientMaxBodySize) never sees this route.
    //
    // The cap is per REQUEST, and the upload client sends one file per
    // request, so MAX_FILE_BYTES plus multipart overhead is the right ceiling.
    // Absent/unparseable Content-Length falls through: it is a hint, not a
    // guarantee (chunked encoding omits it), and the per-file check still
    // backstops correctness. This bounds the honest case, not the hostile one.
    const declaredLength = Number(req.headers.get('content-length'))
    if (Number.isFinite(declaredLength) && declaredLength > MAX_REQUEST_BYTES) {
      return NextResponse.json(
        {
          ok: false,
          error: `request too large (max ${MAX_FILE_BYTES / 1024 / 1024}MB per file)`,
        },
        { status: 413 },
      )
    }
    const form = await req.formData()
    const files = form
      .getAll('files')
      .filter((f): f is File => f instanceof File)
    const immediate = form.get('parseMode') === 'immediate'
    if (files.length === 0) {
      return NextResponse.json(
        { ok: false, error: 'no files provided' },
        { status: 400 },
      )
    }
    if (files.length > MAX_FILES) {
      return NextResponse.json(
        { ok: false, error: `too many files (max ${MAX_FILES})` },
        { status: 400 },
      )
    }
    const bucket = process.env.DOCUMENTS_S3_BUCKET
    const intakePrefix = process.env.INTAKE_S3_PREFIX || 'intake/'
    const localDir = process.env.INTAKE_LOCAL_DIR
    if (!bucket && !localDir) {
      return NextResponse.json(
        {
          ok: false,
          error:
            'no intake destination configured (DOCUMENTS_S3_BUCKET or INTAKE_LOCAL_DIR)',
        },
        { status: 500 },
      )
    }
    // Validate every file (and buffer its bytes once) before uploading any,
    // so a bad file in the batch never leaves a partial upload behind.
    const validated: { name: string; bytes: Uint8Array }[] = []
    const seenNames = new Set<string>()
    for (const file of files) {
      const name = basename(file.name)
      if (!name.toLowerCase().endsWith('.pdf')) {
        return NextResponse.json(
          { ok: false, error: `${name}: only PDFs accepted` },
          { status: 400 },
        )
      }
      if (file.size > MAX_FILE_BYTES) {
        return NextResponse.json(
          {
            ok: false,
            error: `${name}: file too large (max ${MAX_FILE_BYTES / 1024 / 1024}MB)`,
          },
          { status: 400 },
        )
      }
      if (seenNames.has(name)) {
        return NextResponse.json(
          {
            ok: false,
            error: `${name}: duplicate filename in batch (rename and retry)`,
          },
          { status: 400 },
        )
      }
      seenNames.add(name)
      const bytes = new Uint8Array(await file.arrayBuffer())
      if (
        bytes.length < PDF_MAGIC.length ||
        !PDF_MAGIC.every((b, i) => bytes[i] === b)
      ) {
        return NextResponse.json(
          { ok: false, error: `${name}: not a valid PDF` },
          { status: 400 },
        )
      }
      validated.push({ name, bytes })
    }

    const uploaded: string[] = []
    try {
      for (const { name, bytes } of validated) {
        if (bucket) {
          const s3 = new S3Client(s3ClientConfig())
          await s3.send(
            new PutObjectCommand(
              intakePutInput(
                bucket,
                `${intakePrefix}${name}`,
                bytes,
                immediate,
              ),
            ),
          )
        } else {
          await mkdir(localDir!, { recursive: true })
          await writeFile(join(localDir!, name), bytes)
        }
        uploaded.push(name)
      }
    } catch (uploadErr) {
      // Even on a mid-batch S3 failure, audit the files that DID upload
      // so there is a trail of what landed in intake/.
      if (uploaded.length > 0) {
        await initializeDatabase()
        await writeAudit({
          ...auditActor(identity!),
          action: 'import',
          entityType: 'intake_upload',
          entityId: null,
          after: {
            files: uploaded,
            parseMode: immediate ? 'immediate' : 'nightly',
            partial: true,
          },
        })
      }
      return internalError(uploadErr)
    }
    await initializeDatabase()
    await writeAudit({
      ...auditActor(identity!),
      action: 'import',
      entityType: 'intake_upload',
      entityId: null,
      after: {
        files: uploaded,
        parseMode: immediate ? 'immediate' : 'nightly',
      },
    })
    return NextResponse.json({ ok: true, uploaded })
  } catch (err) {
    return internalError(err)
  }
}
