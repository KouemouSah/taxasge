/**
 * Supervisor escalations list (P8-6a): the filters travel to the server, the
 * page math and the SLA helpers.
 */
import { describe, it, expect } from '@jest/globals';
import {
  EMPTY_ESCALATION_FILTERS,
  activeFilterCount,
  escalationQueryParams,
  hoursLeft,
  isStaleConflict,
  pageCount,
} from '../escalations-query';

describe('escalationQueryParams', () => {
  it('sends only the filters that are set', () => {
    expect(escalationQueryParams('pending', EMPTY_ESCALATION_FILTERS, 1, 25)).toEqual({
      status_filter: 'pending', page: 1, page_size: 25,
    });
  });

  it('maps every filter to its query parameter', () => {
    const params = escalationQueryParams('pending', {
      search: '  PAS-2026 ', workflowCode: 'PASAPORTE_NUEVO', locationId: 'loc-1',
      escalatedBy: 'user-1', priority: 'URGENT', slaState: 'overdue',
    }, 3, 25);
    expect(params).toEqual({
      status_filter: 'pending', page: 3, page_size: 25, search: 'PAS-2026',
      workflow_code: 'PASAPORTE_NUEVO', location_id: 'loc-1', escalated_by: 'user-1',
      priority: 'URGENT', sla_state: 'overdue',
    });
  });

  it('resolved escalations have no SLA and include resolved rows', () => {
    const params = escalationQueryParams('resolved', { ...EMPTY_ESCALATION_FILTERS, slaState: 'warning' }, 1);
    expect(params.include_resolved).toBe(true);
    expect(params).not.toHaveProperty('sla_state');
  });

  it('caps the search at the backend limit', () => {
    const params = escalationQueryParams('pending', { ...EMPTY_ESCALATION_FILTERS, search: 'x'.repeat(150) }, 1);
    expect(String(params.search)).toHaveLength(100);
  });
});

describe('helpers', () => {
  it('counts pages, never fewer than one', () => {
    expect(pageCount(0, 25)).toBe(1);
    expect(pageCount(25, 25)).toBe(1);
    expect(pageCount(26, 25)).toBe(2);
  });

  it('counts the active filters', () => {
    expect(activeFilterCount(EMPTY_ESCALATION_FILTERS)).toBe(0);
    expect(activeFilterCount({ ...EMPTY_ESCALATION_FILTERS, search: ' ', priority: 'HIGH' })).toBe(1);
  });

  it('gives the whole hours before expiry, zero once past', () => {
    const now = Date.parse('2026-12-28T10:00:00Z');
    expect(hoursLeft('2026-12-28T15:30:00Z', now)).toBe(5);
    expect(hoursLeft('2026-12-28T09:00:00Z', now)).toBe(0);
    expect(hoursLeft(null, now)).toBeNull();
  });

  it('treats 404 and 409 as a stale list', () => {
    expect(isStaleConflict(409)).toBe(true);
    expect(isStaleConflict(404)).toBe(true);
    expect(isStaleConflict(403)).toBe(false);
    expect(isStaleConflict(undefined)).toBe(false);
  });
});
