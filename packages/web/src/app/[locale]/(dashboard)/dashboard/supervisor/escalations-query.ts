/**
 * Supervisor escalations list (P8-6a): server-side pagination and filters.
 * GET /supervisor/escalations returns { items, total, page, page_size };
 * GET /supervisor/escalations/facets lists the filter values in scope.
 */
import type { Escalation } from './types';

export type SlaState = 'ok' | 'warning' | 'overdue';
export type EscalationPriority = 'URGENT' | 'HIGH' | 'NORMAL' | 'LOW';

export interface EscalationPage {
  items: Escalation[];
  total: number;
  page: number;
  page_size: number;
}

export interface EscalationFacet {
  value: string;
  label: string;
  count: number;
}

export interface EscalationFacets {
  workflows: EscalationFacet[];
  sites: EscalationFacet[];
  escalators: EscalationFacet[];
  sla: Record<SlaState, number>;
  priorities: Partial<Record<EscalationPriority, number>>;
}

export interface EscalationFilters {
  search: string;
  workflowCode: string;
  locationId: string;
  escalatedBy: string;
  priority: '' | EscalationPriority;
  slaState: '' | SlaState;
}

export const EMPTY_ESCALATION_FILTERS: EscalationFilters = {
  search: '',
  workflowCode: '',
  locationId: '',
  escalatedBy: '',
  priority: '',
  slaState: '',
};

export const ESCALATION_PAGE_SIZE = 25;

/** Query parameters of GET /supervisor/escalations (empty filters omitted). */
export function escalationQueryParams(
  status: 'pending' | 'resolved',
  filters: EscalationFilters,
  page: number,
  pageSize: number = ESCALATION_PAGE_SIZE,
): Record<string, string | number | boolean> {
  const params: Record<string, string | number | boolean> = {
    status_filter: status,
    page,
    page_size: pageSize,
  };
  if (status === 'resolved') params.include_resolved = true;
  const search = filters.search.trim();
  if (search) params.search = search.slice(0, 100);
  if (filters.workflowCode) params.workflow_code = filters.workflowCode;
  if (filters.locationId) params.location_id = filters.locationId;
  if (filters.escalatedBy) params.escalated_by = filters.escalatedBy;
  if (filters.priority) params.priority = filters.priority;
  if (filters.slaState && status === 'pending') params.sla_state = filters.slaState;
  return params;
}

export function activeFilterCount(filters: EscalationFilters): number {
  return Object.values(filters).filter((v) => String(v).trim() !== '').length;
}

export function pageCount(total: number, pageSize: number = ESCALATION_PAGE_SIZE): number {
  return Math.max(1, Math.ceil(total / pageSize));
}

export const SLA_BADGE: Record<SlaState, string> = {
  ok: 'bg-success-subtle text-success-subtle-foreground',
  warning: 'bg-warning-subtle text-warning-subtle-foreground',
  overdue: 'bg-destructive-subtle text-destructive-subtle-foreground',
};

/** Whole hours left before the escalation expires (sent back to dispatch); 0 when past. */
export function hoursLeft(expiresAt: string | null | undefined, now: number = Date.now()): number | null {
  if (!expiresAt) return null;
  const ms = new Date(expiresAt).getTime() - now;
  return Number.isFinite(ms) ? Math.max(0, Math.floor(ms / 3_600_000)) : null;
}

/** A 404/409 on an action means the list is stale (decided or moved meanwhile). */
export function isStaleConflict(status: number | undefined): boolean {
  return status === 404 || status === 409;
}
