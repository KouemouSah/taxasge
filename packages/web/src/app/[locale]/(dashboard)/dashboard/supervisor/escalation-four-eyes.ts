/**
 * Four-eyes rule on escalations (P8-3): whoever escalated a request never
 * handles that escalation (approve, reject, resolve, assign). The backend
 * refuses it (403 ERR_OWN_ESCALATION); the list flags those rows with
 * `escalated_by_me` so the page offers no action on them and never puts them
 * in a bulk selection.
 */
import type { Escalation } from './types';

export function canHandleEscalation(esc: Pick<Escalation, 'escalated_by_me'> | null | undefined): boolean {
  return !!esc && !esc.escalated_by_me;
}

/** Ids a bulk action may cover among the visible rows. */
export function selectableEscalationIds(rows: readonly Escalation[] | undefined): string[] {
  return (rows ?? []).filter(canHandleEscalation).map((e) => e.queue_id);
}

/** Keep only the selected ids still visible and handleable (a refetch can
 * drop rows or turn one into the caller's own escalation). */
export function pruneEscalationSelection(selected: ReadonlySet<string>, rows: readonly Escalation[] | undefined): Set<string> {
  const allowed = new Set(selectableEscalationIds(rows));
  return new Set(Array.from(selected).filter((id) => allowed.has(id)));
}
