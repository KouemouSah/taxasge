import { describe, it, expect } from '@jest/globals'
import { runBulk } from '../bulk-actions'

describe('runBulk', () => {
  it('reports every success when all requests pass', async () => {
    const out = await runBulk(['a', 'b'], async () => 'ok')
    expect(out.succeeded).toEqual(['a', 'b'])
    expect(out.failed).toEqual([])
  })

  it('keeps going after a failure and names the failed ids', async () => {
    const seen: string[] = []
    const boom = new Error('403')
    const out = await runBulk(new Set(['a', 'b', 'c']), async (id) => {
      seen.push(id)
      if (id === 'b') throw boom
      return id
    })
    expect(seen).toEqual(['a', 'b', 'c'])
    expect(out.succeeded).toEqual(['a', 'c'])
    expect(out.failed).toEqual([{ id: 'b', error: boom }])
  })
})
