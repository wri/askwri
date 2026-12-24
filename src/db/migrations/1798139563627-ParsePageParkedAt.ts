import { MigrationInterface, QueryRunner } from 'typeorm'

/**
 * parse_pages.parked_at — when a page was first parked by an HTTP 402 on
 * batch submit (worker/parsing/batch.py:_park).
 *
 * The nightly retry refreshes updated_at on every attempt (submit claims the
 * page, _park writes it back), so updated_at cannot measure how long a page
 * has been waiting for the account balance. parked_at is set once and kept
 * across retries; _release_expired_parked releases the document to real time
 * once it is older than parse_batch_retry_days.
 */
export class Migration1798139563627 implements MigrationInterface {
  name = 'Migration1798139563627'

  public async up(q: QueryRunner): Promise<void> {
    await q.query(`ALTER TABLE parse_pages ADD COLUMN parked_at timestamptz`)
  }

  public async down(q: QueryRunner): Promise<void> {
    await q.query(`ALTER TABLE parse_pages DROP COLUMN IF EXISTS parked_at`)
  }
}
