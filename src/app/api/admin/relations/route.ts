import { NextRequest, NextResponse } from 'next/server'
import { initializeDatabase } from '../../../../db/data-source'
import {
  listRelations,
  createManualRelation,
  conflictMessage,
} from '../../../../db/queries/documentRelations'
import { requireIdentity, identityName } from '../../../../lib/auth/identity'
import { internalError } from '../../../../lib/api-error'

export const runtime = 'nodejs'
export const dynamic = 'force-dynamic'

const UUID_RE =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
const STATUSES = new Set(['suggested', 'confirmed', 'rejected'])

export async function GET(req: NextRequest) {
  const { response } = await requireIdentity(req)
  if (response) return response
  // Validate supplied filters before touching the database; an invalid or
  // repeated filter must never silently broaden the request.
  const params = req.nextUrl.searchParams
  const docIdValues = params.getAll('docId')
  const statusValues = params.getAll('status')
  if (docIdValues.length > 1 || statusValues.length > 1) {
    return NextResponse.json(
      {
        ok: false,
        error: 'docId and status must each be supplied at most once',
      },
      { status: 400 },
    )
  }
  const docId = docIdValues[0]
  const status = statusValues[0]
  if (docId !== undefined && !UUID_RE.test(docId)) {
    return NextResponse.json(
      { ok: false, error: 'docId must be a UUID' },
      { status: 400 },
    )
  }
  if (status !== undefined && !STATUSES.has(status)) {
    return NextResponse.json(
      { ok: false, error: 'status must be suggested|confirmed|rejected' },
      { status: 400 },
    )
  }
  try {
    await initializeDatabase()
    const relations = await listRelations(status, docId)
    return NextResponse.json({ ok: true, relations })
  } catch (err) {
    return internalError(err)
  }
}

export async function POST(req: NextRequest) {
  const { response, identity } = await requireIdentity(req)
  if (response) return response
  try {
    const body = await req.json()
    if (!body?.translationDocId || !body?.originalDocId) {
      return NextResponse.json(
        { ok: false, error: 'translationDocId and originalDocId are required' },
        { status: 400 },
      )
    }
    await initializeDatabase()
    const relation = await createManualRelation(
      body.translationDocId,
      body.originalDocId,
      identityName(identity),
    )
    if ('conflict' in relation) {
      return NextResponse.json(
        { ok: false, error: conflictMessage(relation.reason) },
        { status: 409 },
      )
    }
    return NextResponse.json({ ok: true, relation })
  } catch (err) {
    return internalError(err)
  }
}
