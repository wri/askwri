/**
 * Runs a generation-2 evalset (evaluation/evalsets/*.json) against a
 * deployed AskWRI instance via its public retrieval gateway.
 *
 * Scores retrieval at two grains, both keyed on ids the gateway returns
 * verbatim: documents (the sets' `external_id` is exactly the gateway's
 * `doc_id`) and, for cases whose fixture carries `expected_passages`, the
 * chunks inside them (`chunk_id`). No local search service, no corpus, no AWS
 * credentials.
 *
 * Retrieval params are deliberately NOT sent — the gateway applies its own
 * deployed presets, so this measures the system as users experience it.
 *
 * Positive cases score ranking quality (average precision over the returned
 * list) and coverage (recall over the expected docs present in the target's
 * corpus). Cases expecting no documents ("Has WRI written about X?" where it
 * hasn't) are scored as abstentions and reported separately. Abstaining
 * means an empty result OR the off-topic flag firing (issue #354): the flag
 * is the shipped abstention contract, and documents may remain under its
 * banner by design.
 *
 * Chunk grain is scored the same way and reported apart, over the subset of
 * cases that have passage ground truth — the answer sets are being migrated to
 * it cluster by cluster, so a case without it is unscored at that grain rather
 * than zero.
 *
 * Usage:
 *   npm run eval:qa                                   every set in EVALSET_DIR
 *   npx tsx evaluation/run-evalset.ts <evalset.json>   one set
 *   EVAL_TARGET=https://... npm run eval:qa            a different instance
 */

import './lib/decompressing-fetch'
import * as fs from 'fs'
import * as path from 'path'
import {
  assertChunkMetricsValid,
  averagePrecision,
  calculateChunkMetrics,
  calculateSetMetrics,
  calculateUrlMetrics,
  chunkCoverage,
  docCoverage,
  extractUrlSlug,
  latencySummary,
} from './lib/metrics'
import { isAbstained, isFalseAbstention } from './lib/abstention'
import { facetSignals, type FacetMode } from './lib/facet-signals'
import {
  expansionArm,
  facetsForCase,
  facetsManifest,
  gatewayBody,
  validateFacetCaseIds,
  type FacetInput,
} from './lib/gateway-body'
import { checkGate, loadGateBaseline } from './lib/gate'

const TARGET = process.env.EVAL_TARGET || 'https://qa.askwri-app.org'
const QUERY_TIMEOUT_MS = 120_000

// Fixtures are versioned with the harness so a report can be traced back to the
// exact ground truth that produced it.
const EVALSET_DIR = path.join(__dirname, 'evalsets')

/**
 * One chunk of a source document, named by the `chunk_id` the fixture resolved
 * against the target's own index. The fixtures carry the verbatim text and its
 * translation too; scoring needs only the id.
 */
interface ExpectedPassage {
  doc_id: string
  chunk_id: string
}

interface EvalCase {
  id: string
  question: string
  query_type?: string
  source_language?: string
  expected_external_ids?: string[]
  retrieval_ground_truth?: {
    expected_external_ids?: string[]
    expected_passages?: ExpectedPassage[]
  }
  /** Gen-1 golden set only — see the URL branch in runCase. */
  expected_urls?: string[]
}

/**
 * A case expecting no documents at all ("Has WRI written about X?" where the
 * answer is no) asks a different question of the system than a case expecting
 * a document set, and is scored differently — see CaseResult.
 */
type Polarity = 'positive' | 'negative'

interface CaseResult {
  /**
   * Every key of the fixture case is passed through verbatim (difficulty,
   * source_language, notes, whatever the set authors add), so report consumers
   * can pivot on any fixture dimension without joining back to the evalset.
   * Computed fields below are written after the pass-through and win on
   * collision.
   */
  [fixtureKey: string]: unknown
  test_case_id: string
  question: string
  query_type?: string
  source_language?: string
  polarity: Polarity
  expected_ids: string[]
  /** Expected docs absent from the target's corpus — these cap recall. */
  missing_from_corpus: string[]
  recall_ceiling: number
  retrieved_ids: string[]
  /**
   * Positive cases only. Both metrics score against the attainable expected
   * docs (those present in the target's corpus), so corpus gaps show up in
   * missing_from_corpus, not as retrieval misses. null when no expected doc
   * is attainable — nothing was measurable, and the case is excluded from
   * set-level means.
   */
  matched?: string[]
  average_precision?: number | null
  attainable_recall?: number | null
  /** How many attainable expected docs were retrieved — attainable_recall's numerator. */
  attainable_retrieved?: number | null
  /**
   * Negative cases only: the target abstained — an empty result, or the
   * off-topic flag firing (issue #354's shipped abstention contract).
   */
  abstained?: boolean
  /**
   * The target's off-topic verdict for this query (the P3 slice 6 signal),
   * false when the target predates the signal. Absent when the query failed —
   * no response, no verdict.
   */
  likely_off_topic?: boolean
  /**
   * Chunk grain. Empty when the fixture case carries no `expected_passages` —
   * the answer sets are being migrated to passage ground truth cluster by
   * cluster, and an un-migrated case is unscored here, not zero.
   */
  expected_chunk_ids: string[]
  /** Expected chunks whose document is absent from the corpus — these cap chunk recall. */
  chunks_missing_from_corpus: string[]
  /** Every returned chunk in rank order, undeduped — the list chunk AP scores. */
  retrieved_chunk_ids: string[]
  chunk_average_precision?: number | null
  chunk_attainable_recall?: number | null
  /** How many attainable expected chunks were retrieved — chunk_attainable_recall's numerator. */
  chunk_attainable_retrieved?: number | null
  /**
   * Recall crediting a neighbouring chunk at half weight. Read against
   * chunk_attainable_recall: a gap between them is chunk-boundary drift
   * (the passage was found, one chunk over), not a retrieval miss.
   */
  chunk_recall_with_adjacent?: number | null
  /** Wall clock for the whole query round-trip, as a user would feel it. */
  execution_time_ms: number
  /**
   * The search service's own processing time (its debug.total_ms, passed
   * through by the gateway). Wall minus this is network + gateway overhead.
   * null when the gateway didn't report it, or the query failed.
   */
  service_time_ms: number | null
  /**
   * Dollars the search service spent answering this query (its usage.total_usd,
   * passed through by the gateway). $0 is real — the service caches
   * translations and query embeddings, so repeat questions cost nothing.
   * null when the target predates usage metering, or the query failed.
   */
  cost_usd: number | null
  /**
   * Doc ids the target excluded via hard facets (its debug.excluded_doc_ids,
   * populated only because gatewayBody sends return_intermediate_results
   * when facets are in play). null when the run sent no facets, the target
   * didn't report them, or the query failed. Task 8's leakage metric
   * reads this against retrieved_ids.
   */
  excluded_doc_ids: string[] | null
  /**
   * The arm the target answered in (its debug.facet_mode, #522). null when the
   * target predates the signal. The arm comes from service env, so this field —
   * not the run's intention — is what makes a report attributable.
   */
  facet_mode: FacetMode | null
  /**
   * Doc ids the boost rewarded (its debug.boosted_doc_ids). null outside the
   * boost arm. Empty with facet_mode "boost" means the weight never reached a
   * document: an inconclusive arm, not a lost one.
   */
  boosted_doc_ids: string[] | null
  /** The fixed facets this case was measured with ([] when the lever is off). */
  facets: FacetInput[]
  error?: string
}

/** Gen-2 sets carry expected ids at the top level (cite) or nested (answer). */
function expectedIdsOf(tc: EvalCase): string[] {
  return (
    tc.expected_external_ids ??
    tc.retrieval_ground_truth?.expected_external_ids ??
    []
  )
}

/**
 * The chunks a case expects, deduped. Only the answer sets carry these, and
 * only for the clusters migrated so far; everything else scores doc grain
 * alone.
 */
function expectedChunksOf(tc: EvalCase): ExpectedPassage[] {
  const passages = tc.retrieval_ground_truth?.expected_passages ?? []
  const seen = new Set<string>()
  return passages.filter((p) => {
    if (!p.chunk_id || seen.has(p.chunk_id)) return false
    seen.add(p.chunk_id)
    return true
  })
}

async function getJson(url: string): Promise<any> {
  const response = await fetch(url, {
    signal: AbortSignal.timeout(QUERY_TIMEOUT_MS),
  })
  if (!response.ok) throw new Error(`GET ${url} → ${response.status}`)
  return response.json()
}

/**
 * Every external_id the target can currently return. An expected doc absent
 * here is a corpus gap, not a retrieval miss — the distinction is the
 * difference between a bug report and a data request.
 */
async function fetchCorpusIds(): Promise<Set<string>> {
  const data = await getJson(`${TARGET}/api/catalog`)
  const ids = new Set<string>()
  for (const item of data.items ?? []) {
    const filePath = item.meta?.file_path
    if (filePath) ids.add(path.basename(filePath).replace(/\.pdf$/, ''))
  }
  return ids
}

/**
 * One entry of the gateway's ranked list. The gateway returns chunks, several
 * of which can belong to one document — doc-grain scoring collapses them (see
 * bestPerDoc), chunk-grain scoring keeps them.
 */
interface RetrievedChunk {
  doc_id: string
  /** null when the target returned no chunk id — then only doc grain is scorable. */
  chunk_id: string | null
  url: string
}

async function queryTarget(
  question: string,
  mode: 'cite' | 'answer',
  facets: FacetInput[],
): Promise<{
  hits: RetrievedChunk[]
  serviceMs: number | null
  costUsd: number | null
  excludedDocIds: string[] | null
  boostedDocIds: string[] | null
  facetMode: FacetMode | null
  likelyOffTopic: boolean
}> {
  const response = await fetch(`${TARGET}/api/llamaindex`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(gatewayBody(question, mode, facets)),
    signal: AbortSignal.timeout(QUERY_TIMEOUT_MS),
  })
  if (!response.ok) {
    throw new Error(`POST /api/llamaindex → ${response.status}`)
  }
  const data = await response.json()
  if (!data.ok) throw new Error(data.error ?? 'gateway returned ok:false')
  // Rank order is preserved. The gateway echoes the retrieved chunk's id in
  // meta.raw.chunk_id; kps[].passage_id falls back to the doc_id when there is
  // none, so it is not a substitute — an absent chunk id must stay absent.
  const hits: RetrievedChunk[] = (data.docs ?? []).map((d: any) => ({
    doc_id: d.doc_id,
    chunk_id: d.meta?.raw?.chunk_id ?? null,
    url: d.url ?? '',
  }))
  // The search service's off-topic verdict (P3 slice 6) passes through the
  // gateway at the top level of the response. `=== true` keeps targets that
  // predate the signal scoring the old way: no docs, no abstention.
  const signals = facetSignals(data.debug)
  return {
    hits,
    serviceMs: data.debug?.total_ms ?? null,
    costUsd: data.usage?.total_usd ?? null,
    excludedDocIds: signals.excludedDocIds,
    boostedDocIds: signals.boostedDocIds,
    facetMode: signals.facetMode,
    likelyOffTopic: data.likely_off_topic === true,
  }
}

/** The best-ranked hit per document — the list doc-grain scoring measures. */
function bestPerDoc(hits: RetrievedChunk[]): RetrievedChunk[] {
  const seen = new Set<string>()
  return hits.filter((h) => {
    if (seen.has(h.doc_id)) return false
    seen.add(h.doc_id)
    return true
  })
}

async function runCase(
  tc: EvalCase,
  mode: 'cite' | 'answer',
  corpusIds: Set<string>,
): Promise<CaseResult> {
  // TEMPORARY: the URL branch exists only so the gen-1 English golden set
  // (evaluation/golden-dataset.json, keyed on expected_urls) can serve as the
  // regression baseline for corpus changes. Once the gen-2 evalsets have
  // expanded expected-document coverage and a committed before/after baseline
  // of their own, golden-dataset.json retires and this branch goes with it.
  // URL↔filename matching is fuzzy, so URL sets skip the corpus-gap check and
  // report raw recall (ceiling 1).
  const byUrl = (tc.expected_urls ?? []).length > 0
  const expected = byUrl ? tc.expected_urls! : expectedIdsOf(tc)
  const polarity: Polarity = expected.length === 0 ? 'negative' : 'positive'
  const missing = byUrl ? [] : expected.filter((id) => !corpusIds.has(id))
  // A negative case has no expected documents to be missing, so nothing caps
  // it — a ceiling of 0 here would read as a corpus gap that doesn't exist.
  const ceiling =
    byUrl || polarity === 'negative'
      ? 1
      : (expected.length - missing.length) / expected.length
  // A chunk is attainable only if its document is in the corpus. Chunk ids
  // resolved against an index that has since been re-ingested would also be
  // unattainable, and the catalog can't reveal that — it would show up as a
  // whole set scoring zero at chunk grain while doc grain stays healthy.
  const expectedChunks = byUrl ? [] : expectedChunksOf(tc)
  const expectedChunkIds = expectedChunks.map((p) => p.chunk_id)
  const missingChunks = expectedChunks
    .filter((p) => !corpusIds.has(p.doc_id))
    .map((p) => p.chunk_id)
  const attainableChunks = expectedChunks.filter(
    (p) => !missingChunks.includes(p.chunk_id),
  )
  const facets = facetsForCase(tc.id)
  const start = Date.now()

  const base = {
    ...tc,
    test_case_id: tc.id,
    polarity,
    expected_ids: expected,
    missing_from_corpus: missing,
    recall_ceiling: ceiling,
    expected_chunk_ids: expectedChunkIds,
    chunks_missing_from_corpus: missingChunks,
    facets,
  }

  try {
    const {
      hits,
      serviceMs,
      costUsd,
      excludedDocIds,
      boostedDocIds,
      facetMode,
      likelyOffTopic,
    } = await queryTarget(tc.question, mode, facets)
    const docs = bestPerDoc(hits)
    // URL sets score gateway urls with slug matching; id sets score doc_ids
    // exactly. expected_ids/retrieved_ids hold urls for URL sets.
    const retrieved = byUrl ? docs.map((d) => d.url) : docs.map((d) => d.doc_id)
    // Undeduped and in rank order: two chunks of one document are two results
    // at this grain, and their ranks are exactly what chunk AP scores.
    const retrievedChunkIds = hits
      .map((h) => h.chunk_id)
      .filter((id): id is string => id != null)

    // A negative case is abstained when the target returns nothing OR the
    // off-topic flag fires. The flag is the shipped abstention contract
    // (issue #354, P3 slice 6): the UI shows the "nothing relevant" banner
    // and keeps the user in control, so documents may remain underneath it —
    // the guardrail scores the signal, not the doc count alone.
    if (polarity === 'negative') {
      const abstained = isAbstained(retrieved.length, likelyOffTopic)
      console.log(
        `  ${tc.id.padEnd(40)} ${
          abstained
            ? likelyOffTopic
              ? 'abstained (off-topic flag)'
              : 'abstained (no docs)'
            : `returned ${retrieved.length} docs (not flagged)`
        }`,
      )
      return {
        ...base,
        retrieved_ids: retrieved,
        retrieved_chunk_ids: retrievedChunkIds,
        likely_off_topic: likelyOffTopic,
        abstained,
        execution_time_ms: Date.now() - start,
        service_time_ms: serviceMs,
        cost_usd: costUsd,
        excluded_doc_ids: excludedDocIds,
        facet_mode: facetMode,
        boosted_doc_ids: boostedDocIds,
      }
    }

    const m = byUrl
      ? calculateUrlMetrics(expected, retrieved)
      : calculateSetMetrics(expected, retrieved)

    // Ranking metrics compare like against like: URL sets match on slugs,
    // id sets on doc_ids. Only attainable expected docs enter the
    // denominators — a corpus gap is a data request, not a retrieval miss.
    const attainable = expected.filter((e) => !missing.includes(e))
    const expectedKeys = byUrl ? attainable.map(extractUrlSlug) : attainable
    const retrievedKeys = byUrl ? retrieved.map(extractUrlSlug) : retrieved
    const retrievedKeySet = new Set(retrievedKeys)
    const docHits = expectedKeys.filter((k) => retrievedKeySet.has(k)).length
    const ap =
      attainable.length > 0
        ? averagePrecision(expectedKeys, retrievedKeys)
        : null
    const aRecall = attainable.length > 0 ? docHits / expectedKeys.length : null

    // Chunk grain, scored exactly like doc grain: AP for where the expected
    // passages sit in the returned list, recall over the attainable ones.
    // Precision is left out for the same reason it is at doc grain — the
    // fixtures label the passages backing each key fact, not every relevant
    // chunk, so an unlabeled result is unlabeled, not wrong.
    const chunkMetrics = calculateChunkMetrics(
      attainableChunks,
      hits
        .filter((h) => h.chunk_id != null)
        .map((h) => ({ chunk_id: h.chunk_id as string, doc_id: h.doc_id })),
    )
    assertChunkMetricsValid(chunkMetrics, tc.id)
    const attainableChunkIds = attainableChunks.map((p) => p.chunk_id)
    const chunkHits = chunkMetrics.exact_matches.length
    const scoredChunks = attainableChunks.length > 0
    const chunkAp = scoredChunks
      ? averagePrecision(attainableChunkIds, retrievedChunkIds)
      : null
    const chunkRecall = scoredChunks
      ? chunkHits / attainableChunkIds.length
      : null

    const capped =
      attainable.length === 0
        ? ' (all expected docs absent from corpus)'
        : missing.length > 0
          ? ` (ceiling ${(ceiling * 100).toFixed(0)}%)`
          : ''
    const pct = (v: number | null) =>
      v === null ? '  —' : `${(v * 100).toFixed(0).padStart(3)}%`
    // Chunk numbers only appear for cases that have passage ground truth; a
    // dash column for the un-migrated ones would read as a zero.
    const chunkCols = scoredChunks
      ? `  cAP ${pct(chunkAp)}  cR ${pct(chunkRecall)} ` +
        `(${chunkHits}/${attainableChunkIds.length})`
      : ''
    console.log(
      `  ${tc.id.padEnd(40)} AP ${pct(ap)}  aR ${pct(aRecall)}${chunkCols}${capped}`,
    )
    return {
      ...base,
      retrieved_ids: retrieved,
      retrieved_chunk_ids: retrievedChunkIds,
      matched: m.matched,
      average_precision: ap,
      attainable_recall: aRecall,
      attainable_retrieved: attainable.length > 0 ? docHits : null,
      chunk_average_precision: chunkAp,
      chunk_attainable_recall: chunkRecall,
      chunk_attainable_retrieved: scoredChunks ? chunkHits : null,
      chunk_recall_with_adjacent: scoredChunks
        ? chunkMetrics.recall_with_adjacent
        : null,
      execution_time_ms: Date.now() - start,
      service_time_ms: serviceMs,
      cost_usd: costUsd,
      excluded_doc_ids: excludedDocIds,
      facet_mode: facetMode,
      boosted_doc_ids: boostedDocIds,
      likely_off_topic: likelyOffTopic,
    }
  } catch (error: any) {
    console.log(`  ${tc.id.padEnd(40)} ERROR: ${error.message}`)
    // A failed query proves nothing either way; count it against the target so
    // errors can't quietly improve a score. A case with nothing attainable
    // stays null — there was nothing to score even before the error.
    const scorable = expected.length - missing.length > 0
    const scorableChunks = attainableChunks.length > 0
    const failure =
      polarity === 'negative'
        ? { abstained: false }
        : {
            matched: [],
            average_precision: scorable ? 0 : null,
            attainable_recall: scorable ? 0 : null,
            attainable_retrieved: scorable ? 0 : null,
            chunk_average_precision: scorableChunks ? 0 : null,
            chunk_attainable_recall: scorableChunks ? 0 : null,
            chunk_attainable_retrieved: scorableChunks ? 0 : null,
            chunk_recall_with_adjacent: scorableChunks ? 0 : null,
          }
    return {
      ...base,
      retrieved_ids: [],
      retrieved_chunk_ids: [],
      ...failure,
      execution_time_ms: Date.now() - start,
      service_time_ms: null,
      cost_usd: null,
      excluded_doc_ids: null,
      facet_mode: null,
      boosted_doc_ids: null,
      error: error.message,
    }
  }
}

/**
 * Mean of a per-case metric over the cases where it was measurable. null
 * values (nothing attainable) are excluded rather than counted as zero, so a
 * corpus gap can't drag a score down.
 */
function meanMeasurable(
  cases: CaseResult[],
  pick: (r: CaseResult) => number | null | undefined,
): number {
  const values = cases.map(pick).filter((v): v is number => v != null)
  return values.reduce((sum, v) => sum + v, 0) / (values.length || 1)
}

/**
 * The gen-2 sets tag every case with one of eight query types (topic_discovery,
 * geography_constrained, binary_presence, …). A run-wide mean hides which of
 * them the target is bad at; this is the breakdown that shows it.
 */
function byQueryType(results: CaseResult[]) {
  const types = [
    ...new Set(results.map((r) => r.query_type ?? 'untyped')),
  ].sort()
  return types.map((query_type) => {
    const group = results.filter(
      (r) => (r.query_type ?? 'untyped') === query_type,
    )
    const positives = group.filter((r) => r.polarity === 'positive')
    const negatives = group.filter((r) => r.polarity === 'negative')
    const chunked = positives.filter((r) => r.expected_chunk_ids.length > 0)
    return {
      query_type,
      cases_positive: positives.length,
      cases_negative: negatives.length,
      map: meanMeasurable(positives, (r) => r.average_precision),
      attainable_recall: meanMeasurable(positives, (r) => r.attainable_recall),
      negatives_abstained: negatives.filter((r) => r.abstained).length,
      cases_chunk_scored: chunked.length,
      chunk_map: chunked.length
        ? meanMeasurable(chunked, (r) => r.chunk_average_precision)
        : null,
      chunk_attainable_recall: chunked.length
        ? meanMeasurable(chunked, (r) => r.chunk_attainable_recall)
        : null,
    }
  })
}

async function runEvalset(
  evalsetPath: string,
  modeFlag: string | undefined,
  service: Record<string, any>,
  corpusIds: Set<string>,
) {
  const evalset = JSON.parse(fs.readFileSync(evalsetPath, 'utf-8'))
  const cases: EvalCase[] = evalset.test_cases ?? []

  // Cite sets hold expected ids at the top level; answer sets nest them under
  // retrieval_ground_truth. Explicit --mode wins.
  const mode: 'cite' | 'answer' =
    modeFlag === 'cite' || modeFlag === 'answer'
      ? modeFlag
      : cases[0]?.retrieval_ground_truth
        ? 'answer'
        : 'cite'

  const manifest = facetsManifest()

  console.log(
    `\n${path.basename(evalsetPath)} — ${cases.length} cases [mode: ${mode}]\n`,
  )

  const results: CaseResult[] = []
  for (const tc of cases) {
    results.push(await runCase(tc, mode, corpusIds))
  }

  // Positive and negative cases answer different questions, so they are
  // averaged apart: mixing them would let a growing negative batch move
  // overall_map and overall_attainable_recall on its own.
  const positives = results.filter((r) => r.polarity === 'positive')
  const negatives = results.filter((r) => r.polarity === 'negative')
  const ceilinged = results.filter((r) => r.missing_from_corpus.length > 0)
  const abstained = negatives.filter((r) => r.abstained)
  // The inverse guardrail (#354): positive cases the off-topic flag fired
  // on — users would see the "nothing relevant" banner on a query the corpus
  // answers.
  const falseAbstentions = positives.filter((r) =>
    isFalseAbstention(r.polarity, r.likely_off_topic),
  )
  const coverage = docCoverage(positives)
  // Chunk grain covers only the cases migrated to passage ground truth, so its
  // means are taken over those cases alone — never over the whole set.
  const chunkScored = positives.filter((r) => r.expected_chunk_ids.length > 0)
  const chunks = chunkCoverage(positives)

  // Latency covers successful queries only: a failed case's wall clock
  // measures the timeout setting, not the system.
  const succeeded = results.filter((r) => !r.error)
  // Dollars the target spent on this run, summed over queries that reported
  // usage. null when the target reports none (predates usage metering).
  // In-service caches make repeat questions $0, so mean_usd is what THIS run
  // cost per query, not what a cold query costs.
  const caseCosts = succeeded
    .map((r) => r.cost_usd)
    .filter((v): v is number => v != null)
  const totalUsd = caseCosts.reduce((sum, v) => sum + v, 0)
  const cost =
    caseCosts.length > 0
      ? {
          total_usd: Number(totalUsd.toFixed(6)),
          mean_usd: Number((totalUsd / caseCosts.length).toFixed(6)),
          cases_reported: caseCosts.length,
        }
      : null
  const latency = {
    wall: latencySummary(succeeded.map((r) => r.execution_time_ms)),
    service: latencySummary(
      succeeded
        .map((r) => r.service_time_ms)
        .filter((v): v is number => v != null),
    ),
  }

  const report = {
    timestamp: new Date().toISOString(),
    evalset: path.basename(evalsetPath),
    evalset_version: evalset.version,
    target: TARGET,
    mode,
    // Which arm this run measured (#498): the default arm sends no retrieval
    // params, the off arm sends expansion:false. Recorded so two reports can
    // never be compared across arms by accident.
    expansion_arm: expansionArm(),
    // The fixed-facet manifest this run was measured under ({} when the lever
    // is off), so two reports can never be compared across levers by accident.
    facets_manifest: manifest,
    environment: service.environment ?? null,
    keyword_backend: service.keyword_backend ?? null,
    retrieval_backend: service.retrieval_backend ?? null,
    corpus_size: corpusIds.size,
    cases_total: results.length,
    cases_positive: positives.length,
    cases_negative: negatives.length,
    cases_ceilinged: ceilinged.length,
    // overall_* and mean_recall_ceiling cover the positive cases only.
    overall_map: meanMeasurable(positives, (r) => r.average_precision),
    overall_attainable_recall: meanMeasurable(
      positives,
      (r) => r.attainable_recall,
    ),
    mean_recall_ceiling: meanMeasurable(positives, (r) => r.recall_ceiling),
    // Doc-level coverage, always read alongside attainable recall: a document
    // dropped from the corpus raises the recall (smaller denominator) but
    // lowers expected_docs_in_corpus, so the trade stays visible.
    expected_docs: coverage.expected,
    expected_docs_in_corpus: coverage.in_corpus,
    expected_docs_retrieved: coverage.retrieved,
    // Chunk grain. null across the board for a set with no passage ground
    // truth (every cite set, and the answer cases not yet migrated) — an
    // unscored grain reads as null, not as a zero score.
    cases_chunk_scored: chunkScored.length,
    overall_chunk_map: chunkScored.length
      ? meanMeasurable(chunkScored, (r) => r.chunk_average_precision)
      : null,
    overall_chunk_attainable_recall: chunkScored.length
      ? meanMeasurable(chunkScored, (r) => r.chunk_attainable_recall)
      : null,
    overall_chunk_recall_with_adjacent: chunkScored.length
      ? meanMeasurable(chunkScored, (r) => r.chunk_recall_with_adjacent)
      : null,
    expected_chunks: chunks.expected,
    expected_chunks_in_corpus: chunks.in_corpus,
    expected_chunks_retrieved: chunks.retrieved,
    negatives_abstained: abstained.length,
    // Inverse guardrail (#354): positives the off-topic flag fired on.
    positives_flagged_off_topic: falseAbstentions.length,
    latency,
    cost,
    by_query_type: byQueryType(results),
    results,
  }

  const reportPath = path.join(
    __dirname,
    'results',
    `evalset-${path.basename(evalsetPath, '.json')}-${Date.now()}.json`,
  )
  fs.mkdirSync(path.dirname(reportPath), { recursive: true })
  fs.writeFileSync(reportPath, JSON.stringify(report, null, 2))

  console.log(`\n${'='.repeat(72)}`)
  console.log(
    `${positives.length} positive   ` +
      `MAP ${(report.overall_map * 100).toFixed(1)}%   ` +
      `Attainable recall ${(report.overall_attainable_recall * 100).toFixed(1)}% ` +
      `(${coverage.in_corpus}/${coverage.expected} expected docs in corpus, ` +
      `${coverage.retrieved}/${coverage.in_corpus} retrieved)`,
  )
  if (chunkScored.length) {
    console.log(
      `${chunkScored.length}/${positives.length} with passage truth   ` +
        `Chunk MAP ${(report.overall_chunk_map! * 100).toFixed(1)}%   ` +
        `Chunk recall ${(report.overall_chunk_attainable_recall! * 100).toFixed(1)}% ` +
        `(${chunks.retrieved}/${chunks.in_corpus} expected chunks retrieved, ` +
        `${(report.overall_chunk_recall_with_adjacent! * 100).toFixed(1)}% allowing an adjacent chunk)`,
    )
  }
  if (latency.wall) {
    const s = (ms: number) => `${(ms / 1000).toFixed(1)}s`
    console.log(
      `Latency      p50 ${s(latency.wall.p50_ms)}   p95 ${s(latency.wall.p95_ms)}` +
        (latency.service
          ? `   (service p50 ${s(latency.service.p50_ms)})`
          : ''),
    )
  }
  if (cost) {
    console.log(
      `Cost         $${cost.total_usd.toFixed(4)} total   ` +
        `$${cost.mean_usd.toFixed(4)}/query   ` +
        `(${cost.cases_reported}/${succeeded.length} queries reported usage)`,
    )
  }
  if (negatives.length) {
    console.log(
      `${negatives.length} negative   ` +
        `${abstained.length}/${negatives.length} abstained (no docs or off-topic flag)`,
    )
    for (const r of negatives.filter((n) => !n.abstained)) {
      console.log(
        `  - ${r.test_case_id}: ${r.error ?? `${r.retrieved_ids.length} docs`}`,
      )
    }
  }
  if (falseAbstentions.length) {
    console.log(
      `WARNING: ${falseAbstentions.length} positive case(s) flagged off-topic (false abstentions)`,
    )
    for (const r of falseAbstentions) console.log(`  - ${r.test_case_id}`)
  }
  if (report.by_query_type.length > 1) {
    console.log('\nBy query type')
    for (const t of report.by_query_type) {
      const parts: string[] = []
      if (t.cases_positive) {
        parts.push(
          `${String(t.cases_positive).padStart(2)} pos  ` +
            `MAP ${(t.map * 100).toFixed(0).padStart(3)}%  ` +
            `aR ${(t.attainable_recall * 100).toFixed(0).padStart(3)}%` +
            (t.cases_chunk_scored
              ? `  cMAP ${(t.chunk_map! * 100).toFixed(0).padStart(3)}%  ` +
                `cR ${(t.chunk_attainable_recall! * 100).toFixed(0).padStart(3)}%`
              : ''),
        )
      }
      if (t.cases_negative) {
        parts.push(
          `${String(t.cases_negative).padStart(2)} neg  ` +
            `abstained ${t.negatives_abstained}/${t.cases_negative}`,
        )
      }
      console.log(`  ${t.query_type.padEnd(24)} ${parts.join('   ')}`)
    }
  }
  if (ceilinged.length) {
    const missing = new Set(ceilinged.flatMap((r) => r.missing_from_corpus))
    console.log(
      `\n${ceilinged.length}/${results.length} cases capped by corpus gaps ` +
        `(mean ceiling ${(report.mean_recall_ceiling * 100).toFixed(0)}%). ` +
        `${missing.size} expected documents absent from the target:`,
    )
    for (const id of [...missing].sort()) console.log(`  - ${id}`)
  }
  console.log(`Report: ${path.relative(process.cwd(), reportPath)}`)
  return report
}

async function main() {
  // Before any request: a mistyped arm must not reach the target at all.
  const arm = expansionArm()
  const manifest = facetsManifest()
  const args = process.argv.slice(2)
  const consumed: number[] = []
  const valueAfter = (flag: string): string | undefined => {
    const i = args.indexOf(flag)
    if (i < 0) return undefined
    const value = args[i + 1]
    if (!value || value.startsWith('--'))
      throw new Error(`${flag} needs a value`)
    consumed.push(i, i + 1)
    return value
  }
  const modeFlag = valueAfter('--mode')
  const gatePath = valueAfter('--gate')
  const explicit = args.find(
    (a, i) => !a.startsWith('--') && !consumed.includes(i),
  )

  const gateBaseline = gatePath ? loadGateBaseline(gatePath) : undefined
  if (gateBaseline && arm !== 'off')
    throw new Error(
      '--gate measures the deterministic no-facet arm: set EVAL_EXPANSION=off',
    )
  if (gateBaseline && Object.keys(manifest).length > 0)
    throw new Error('--gate measures the no-facet arm: unset EVAL_FACETS')

  const evalsetPaths = explicit
    ? [explicit]
    : fs
        .readdirSync(EVALSET_DIR)
        // Superseded sets may stay in this directory for provenance, named
        // `*_bkupNN.json`. They are still runnable by path, just not by default.
        .filter((f) => f.endsWith('.json') && !f.includes('_bkup'))
        .sort()
        .map((f) => path.join(EVALSET_DIR, f))

  if (evalsetPaths.length === 0) {
    console.error(`No evalsets in ${EVALSET_DIR}`)
    process.exit(1)
  }

  // Before any request: a manifest key that matches no case id in the union of
  // evalsets being run is a typo that would silently measure nothing — fail
  // the run. Validated once here, against the union, so a partial manifest
  // does not abort the first set that happens to lack its keys.
  const knownCaseIds = new Set<string>()
  for (const evalsetPath of evalsetPaths) {
    const evalset = JSON.parse(fs.readFileSync(evalsetPath, 'utf-8'))
    for (const tc of evalset.test_cases ?? []) knownCaseIds.add(tc.id)
  }
  validateFacetCaseIds(knownCaseIds)

  // The target's backend and corpus are the same for every set in a run, so
  // fetch them once and report them once.
  const health = await getJson(`${TARGET}/api/llamaindex`)
  const service = health.hybrid_service ?? {}
  const corpusIds = await fetchCorpusIds()

  console.log(`\nTarget:   ${TARGET}`)
  console.log(
    `Backend:  keyword=${service.keyword_backend} retrieval=${service.retrieval_backend} env=${service.environment}`,
  )
  console.log(`Corpus:   ${corpusIds.size} documents`)
  console.log(`Expansion: ${arm}`)
  const manifestKeys = Object.keys(manifest)
  if (manifestKeys.length > 0)
    console.log(`Facets:    ${manifestKeys.length} case(s) in EVAL_FACETS`)
  if (gateBaseline) console.log(`Gate:      ${gatePath} (no-facet arm)`)

  let gateFailed = false
  for (const evalsetPath of evalsetPaths) {
    const report = await runEvalset(evalsetPath, modeFlag, service, corpusIds)
    if (gateBaseline) {
      const gate = checkGate(report, gateBaseline)
      console.log(gate.message)
      if (!gate.ok) gateFailed = true
    }
  }
  if (gateFailed) process.exitCode = 1
}

main().catch((error) => {
  console.error(`FATAL: ${error.message}`)
  process.exit(1)
})
