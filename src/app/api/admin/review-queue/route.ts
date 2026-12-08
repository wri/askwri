import { NextRequest, NextResponse } from 'next/server'
import { initializeDatabase } from '../../../../db/data-source'
import {
  getJudgePromoted,
  getReviewQueue,
} from '../../../../db/queries/reviewQueue'
import { requireIdentity } from '../../../../lib/auth/identity'
import { internalError } from '../../../../lib/api-error'

export const runtime = 'nodejs'
export const dynamic = 'force-dynamic'

export async function GET(req: NextRequest) {
  const { response } = await requireIdentity(req)
  if (response) return response
  try {
    await initializeDatabase()
    const view = req.nextUrl.searchParams.get('view')
    const items =
      view === 'judge' ? await getJudgePromoted() : await getReviewQueue()
    return NextResponse.json({ ok: true, items })
  } catch (err) {
    return internalError(err)
  }
}
