import { MigrationInterface, QueryRunner } from 'typeorm'

/**
 * Page store and nightly batch parse
 * (docs/superpowers/specs/2026-12-10-large-doc-nightly-batch-parse-design.md).
 *
 * parse_pages: one row per non-blank page of one source file (content_hash),
 * written by the Python worker. Status: pending (not yet parsed), submitted (in
 * an OpenRouter batch), returned (batch answered; the worker finishes it),
 * done, fallback (the page's own text layer). Rows survive a failed parse, so
 * only unfinished pages are paid for again.
 *
 * parse_batches: one row per OpenRouter batch the worker submits.
 *
 * ingestion_jobs.parse_mode: nightly (default) | immediate.
 * ingestion_jobs.awaiting_batch: set only by the worker's queue.defer; the
 * claim skips such jobs. Cleared by the collector, the kill-switch release,
 * the 30h rule, and an admin "Re-ingest now".
 *
 * document_texts.parse_notes: which pages took the image / fallback
 * path or were flagged low_quality. NULL means no notes.
 */
export class Migration1797000000000 implements MigrationInterface {
  name = 'Migration1797000000000'

  public async up(q: QueryRunner): Promise<void> {
    await q.query(`
      CREATE TABLE parse_batches (
        id                  uuid PRIMARY KEY DEFAULT uuid_generate_v4(),
        openrouter_batch_id text UNIQUE,
        eastern_date        date NOT NULL,
        status              text NOT NULL DEFAULT 'submitting',
        request_count       integer NOT NULL DEFAULT 0,
        billed_cost         numeric,
        error               text,
        created_at          timestamptz NOT NULL DEFAULT now(),
        submitted_at        timestamptz,
        completed_at        timestamptz,
        CONSTRAINT chk_parse_batches_status CHECK (status IN
          ('submitting', 'submitted', 'collected', 'empty', 'abandoned', 'orphaned'))
      )`)
    await q.query(
      `CREATE INDEX idx_parse_batches_open ON parse_batches (status)
         WHERE status IN ('submitting', 'submitted')`,
    )
    await q.query(
      `CREATE INDEX idx_parse_batches_date ON parse_batches (eastern_date)`,
    )
    await q.query(`
      CREATE TABLE parse_pages (
        id               uuid PRIMARY KEY DEFAULT uuid_generate_v4(),
        document_id      uuid NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
        content_hash     text NOT NULL,
        page_number      integer NOT NULL,
        status           text NOT NULL DEFAULT 'pending',
        method           text,
        text             text,
        finish           text,
        attempts         integer NOT NULL DEFAULT 0,
        error            text,
        batch_id         uuid REFERENCES parse_batches(id) ON DELETE SET NULL,
        held_by_cap      boolean NOT NULL DEFAULT false,
        s3_key           text NOT NULL,
        oversized        boolean NOT NULL DEFAULT false,
        layer_chars      integer NOT NULL DEFAULT 0,
        quality          numeric,
        flags            jsonb NOT NULL DEFAULT '[]'::jsonb,
        input_tokens     integer,
        output_tokens    integer,
        reasoning_tokens integer,
        cost             numeric,
        created_at       timestamptz NOT NULL DEFAULT now(),
        updated_at       timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT uq_parse_pages_page UNIQUE (document_id, content_hash, page_number),
        CONSTRAINT chk_parse_pages_status CHECK (status IN
          ('pending', 'submitted', 'returned', 'done', 'fallback')),
        CONSTRAINT chk_parse_pages_method CHECK (method IS NULL OR method IN
          ('pdf', 'image', 'text_layer'))
      )`)
    await q.query(
      `CREATE INDEX idx_parse_pages_open ON parse_pages (status)
         WHERE status IN ('pending', 'submitted', 'returned')`,
    )
    await q.query(
      `CREATE INDEX idx_parse_pages_batch ON parse_pages (batch_id)`,
    )
    await q.query(
      `ALTER TABLE ingestion_jobs ADD COLUMN parse_mode text NOT NULL DEFAULT 'nightly'`,
    )
    await q.query(
      `ALTER TABLE ingestion_jobs ADD CONSTRAINT chk_ingestion_jobs_parse_mode
         CHECK (parse_mode IN ('nightly', 'immediate'))`,
    )
    await q.query(
      `ALTER TABLE ingestion_jobs ADD COLUMN awaiting_batch boolean NOT NULL DEFAULT false`,
    )
    await q.query(`ALTER TABLE document_texts ADD COLUMN parse_notes jsonb`)
  }

  public async down(q: QueryRunner): Promise<void> {
    await q.query(
      `ALTER TABLE document_texts DROP COLUMN IF EXISTS parse_notes`,
    )
    await q.query(
      `ALTER TABLE ingestion_jobs DROP COLUMN IF EXISTS awaiting_batch`,
    )
    await q.query(
      `ALTER TABLE ingestion_jobs DROP CONSTRAINT IF EXISTS chk_ingestion_jobs_parse_mode`,
    )
    await q.query(`ALTER TABLE ingestion_jobs DROP COLUMN IF EXISTS parse_mode`)
    await q.query(`DROP TABLE IF EXISTS parse_pages`)
    await q.query(`DROP TABLE IF EXISTS parse_batches`)
  }
}
