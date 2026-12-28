/**
 * Agents admin API (P8-5b): the deactivation reason travels in the query
 * string the backend reads (a JSON body was ignored), and the workload update
 * and deactivation return the work sent back to dispatch.
 */
import { describe, it, expect, jest, beforeEach } from '@jest/globals';

type Call = (url: string, ...rest: unknown[]) => Promise<unknown>;
const post = jest.fn<Call>();
const put = jest.fn<Call>();
jest.mock('@/core/api', () => ({
  __esModule: true,
  fetchClient: {
    post: (...a: unknown[]) => (post as (...x: unknown[]) => unknown)(...a),
    put: (...a: unknown[]) => (put as (...x: unknown[]) => unknown)(...a),
    get: jest.fn(),
    delete: jest.fn(),
    patch: jest.fn(),
  },
}));

// eslint-disable-next-line @typescript-eslint/no-var-requires
const { agentProfilesApi, agentWorkloadApi } = require('../services/api');

const summary = { released_requests: 2, escalations_kept: 1, other_items_kept: 0 };

beforeEach(() => {
  post.mockReset();
  put.mockReset();
});

describe('deactivate', () => {
  it('sends the reason as a query parameter, not in a body', async () => {
    post.mockResolvedValue({ message: 'ok', profile_id: 'p1', ...summary });
    const res = await agentProfilesApi.deactivate('p1', 'left the service');
    expect(post).toHaveBeenCalledWith('/agents/profiles/p1/deactivate', undefined, { reason: 'left the service' });
    expect(res.released_requests).toBe(2);
  });
});

describe('updateWorkload', () => {
  it('returns the workload and the work released', async () => {
    put.mockResolvedValue({ workload: { availability: 'on_leave' }, ...summary });
    const res = await agentWorkloadApi.updateWorkload('p1', { availability: 'on_leave' });
    expect(put).toHaveBeenCalledWith('/agents/profiles/p1/workload', { availability: 'on_leave' });
    expect(res.workload.availability).toBe('on_leave');
    expect(res.escalations_kept).toBe(1);
  });
});
