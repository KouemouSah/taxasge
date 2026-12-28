/**
 * Runs one request per selected company and reports the outcome, instead of
 * stopping at the first failure (Promise.all) and leaving the rest unknown.
 */
export interface BulkOutcome {
  succeeded: string[]
  failed: { id: string; error: unknown }[]
}

export async function runBulk(
  ids: Iterable<string>,
  action: (id: string) => Promise<unknown>,
): Promise<BulkOutcome> {
  const list = Array.from(ids)
  const results = await Promise.allSettled(list.map((id) => action(id)))
  const outcome: BulkOutcome = { succeeded: [], failed: [] }
  results.forEach((r, i) => {
    if (r.status === 'fulfilled') outcome.succeeded.push(list[i])
    else outcome.failed.push({ id: list[i], error: r.reason })
  })
  return outcome
}
