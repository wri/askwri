/** @jest-environment node */
import { AppDataSource } from '@/db/data-source'
import { createManualRelation } from '@/db/queries/documentRelations'

jest.mock('@/db/data-source', () => ({
  AppDataSource: { transaction: jest.fn() },
}))

const transaction = jest.mocked(AppDataSource.transaction)

afterEach(() => jest.resetAllMocks())

it('returns a typed conflict after pair-race recovery rolls back', async () => {
  transaction.mockResolvedValueOnce(null)
  transaction.mockRejectedValueOnce({
    driverError: { constraint: 'UQ_document_relations_pair' },
  })
  transaction.mockRejectedValueOnce({
    driverError: { constraint: 'UQ_document_relations_confirmed' },
  })
  await expect(
    createManualRelation('translation', 'original', 'reviewer'),
  ).resolves.toEqual({ conflict: true, reason: 'already_confirmed' })
  expect(transaction).toHaveBeenCalledTimes(3)
})

it('propagates unknown recovery failures after rollback', async () => {
  transaction.mockResolvedValueOnce(null)
  transaction.mockRejectedValueOnce({
    driverError: { constraint: 'UQ_document_relations_pair' },
  })
  transaction.mockRejectedValueOnce(new Error('audit unavailable'))
  await expect(
    createManualRelation('translation', 'original', 'reviewer'),
  ).rejects.toThrow('audit unavailable')
})
