/**
 * Assignments admin API service (P8-4): only the query parameters and body
 * fields the rewritten /api/v1/assignments routes read are sent.
 */
import { describe, it, expect, jest, beforeEach } from '@jest/globals';

type Call = (url: string, ...rest: unknown[]) => Promise<{ data: unknown }>;
const get = jest.fn<Call>();
const post = jest.fn<Call>();
const put = jest.fn<Call>();
const patch = jest.fn<Call>();
const del = jest.fn<Call>();
jest.mock('@/core/api/client', () => ({
  __esModule: true,
  default: {
    get: (...a: unknown[]) => (get as (...x: unknown[]) => unknown)(...a),
    post: (...a: unknown[]) => (post as (...x: unknown[]) => unknown)(...a),
    put: (...a: unknown[]) => (put as (...x: unknown[]) => unknown)(...a),
    patch: (...a: unknown[]) => (patch as (...x: unknown[]) => unknown)(...a),
    delete: (...a: unknown[]) => (del as (...x: unknown[]) => unknown)(...a),
  },
}));

// eslint-disable-next-line @typescript-eslint/no-var-requires
const { assignmentsApi, ASSIGNMENTS_MAX_LIMIT } = require('../services/api');

const REQUEST_ID = '3f2b8c1e-1111-4222-8333-944455556666';
const AGENT_ID = 'a1b2c3d4-1111-4222-8333-944455556666';

beforeEach(() => {
  for (const fn of [get, post, put, patch, del]) {
    fn.mockReset();
    fn.mockResolvedValue({ data: { id: 'new-assignment' } });
  }
});

describe('getAll', () => {
  it('sends only the kept query parameters, status as status_filter', async () => {
    get.mockResolvedValue({ data: [] });
    await assignmentsApi.getAll({
      agent_profile_id: AGENT_ID,
      status: 'in_progress',
      item_id: REQUEST_ID,
      item_type: 'service_request',
      limit: 20,
      offset: 40,
      // removed filters must never reach the backend
      ...({ assigned_by_profile_id: 'x', priority_level_min: 3, deadline_from: '2026-01-01' } as object),
    });
    expect(get).toHaveBeenCalledTimes(1);
    const [url, config] = get.mock.calls[0] as [string, { params: Record<string, unknown> }];
    expect(url).toBe('/assignments/');
    expect(config.params).toEqual({
      agent_profile_id: AGENT_ID,
      status_filter: 'in_progress',
      item_id: REQUEST_ID,
      item_type: 'service_request',
      limit: 20,
      offset: 40,
    });
  });

  it('caps limit at the backend maximum and defaults offset to 0', async () => {
    get.mockResolvedValue({ data: [] });
    await assignmentsApi.getAll({ limit: 500 });
    const [, config] = get.mock.calls[0] as [string, { params: Record<string, unknown> }];
    expect(ASSIGNMENTS_MAX_LIMIT).toBe(200);
    expect(config.params.limit).toBe(200);
    expect(config.params.offset).toBe(0);
  });
});

describe('write payloads', () => {
  it('createAuto sends only {item_id, item_type}', async () => {
    await assignmentsApi.createAuto({ item_id: REQUEST_ID });
    expect(post).toHaveBeenCalledWith('/assignments/auto', {
      item_id: REQUEST_ID,
      item_type: 'service_request',
    });
  });

  it('createManual sends the contract fields only (priority optional, no deadline_days)', async () => {
    await assignmentsApi.createManual({ item_id: REQUEST_ID, agent_profile_id: AGENT_ID, priority_level: 8, notes: 'n' });
    expect(post.mock.calls[0][1]).toStrictEqual({
      item_id: REQUEST_ID,
      item_type: 'service_request',
      agent_profile_id: AGENT_ID,
      priority_level: 8,
      notes: 'n',
    });
  });

  it('reassign sends no priority_level and resolves with the new assignment', async () => {
    const created = await assignmentsApi.reassign('old-assignment', {
      new_agent_profile_id: AGENT_ID,
      reason: 'supervisor_decision',
    });
    expect(put).toHaveBeenCalledWith('/assignments/old-assignment/reassign', {
      new_agent_profile_id: AGENT_ID,
      reason: 'supervisor_decision',
      notes: undefined,
    });
    expect(created).toEqual({ id: 'new-assignment' });
  });

  it('updatePriority and extendDeadline send integers only', async () => {
    await assignmentsApi.updatePriority('a1', { priority_level: 7 });
    await assignmentsApi.extendDeadline('a1', { additional_days: 14 });
    expect(patch).toHaveBeenNthCalledWith(1, '/assignments/a1/priority', { priority_level: 7 });
    expect(patch).toHaveBeenNthCalledWith(2, '/assignments/a1/deadline', { additional_days: 14 });
  });

  it('getEligibleAgents reads the competent targets of the assignment', async () => {
    get.mockResolvedValue({ data: [{ agent_profile_id: AGENT_ID, is_recommended: true }] });
    const agents = await assignmentsApi.getEligibleAgents('a1');
    expect(get).toHaveBeenCalledWith('/assignments/a1/eligible-agents');
    expect(agents).toEqual([{ agent_profile_id: AGENT_ID, is_recommended: true }]);
  });

  it('cancel calls DELETE /assignments/{id}', async () => {
    await assignmentsApi.cancel('a1');
    expect(del).toHaveBeenCalledWith('/assignments/a1');
  });

  it('exposes no method for the removed routes', () => {
    for (const removed of ['startProcessing', 'complete', 'bulkReassign', 'getStats', 'getPaginated']) {
      expect(assignmentsApi).not.toHaveProperty(removed);
    }
  });
});
