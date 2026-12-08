import { MigrationInterface, QueryRunner } from 'typeorm'

/**
 * Metadata judge (docs/superpowers/specs/2026-12-08-metadata-judge-autopromote-design.md).
 *
 * metadata_judgments — one row per judge run, appended by the Python worker
 * (worker/stages/judge.py). Never updated: a threshold change can be replayed
 * from the stored per-field probabilities without new model calls.
 *
 * documents.verified_by — who vouched for a searchable document's metadata:
 * 'judge' (auto-promoted, not yet human-checked) or 'human'. NULL on rows that
 * predate the judge; only 'judge' drives any UI.
 */
export class Migration1796688000000 implements MigrationInterface {
  name = 'Migration1796688000000'

  public async up(q: QueryRunner): Promise<void> {
    await q.query(`
      CREATE TABLE metadata_judgments (
        id          uuid PRIMARY KEY DEFAULT uuid_generate_v4(),
        document_id uuid NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
        model       text NOT NULL,
        fields      jsonb NOT NULL DEFAULT '{}'::jsonb,
        score       numeric,
        threshold   numeric NOT NULL,
        promoted    boolean NOT NULL DEFAULT false,
        error       text,
        created_at  timestamptz NOT NULL DEFAULT now()
      )`)
    await q.query(
      `CREATE INDEX idx_metadata_judgments_document
         ON metadata_judgments (document_id, created_at DESC)`,
    )
    await q.query(`ALTER TABLE documents ADD COLUMN verified_by text`)
    await q.query(
      `ALTER TABLE documents ADD CONSTRAINT chk_documents_verified_by
         CHECK (verified_by IN ('judge', 'human'))`,
    )
  }

  public async down(q: QueryRunner): Promise<void> {
    await q.query(
      `ALTER TABLE documents DROP CONSTRAINT IF EXISTS chk_documents_verified_by`,
    )
    await q.query(`ALTER TABLE documents DROP COLUMN IF EXISTS verified_by`)
    await q.query(`DROP TABLE IF EXISTS metadata_judgments`)
  }
}
