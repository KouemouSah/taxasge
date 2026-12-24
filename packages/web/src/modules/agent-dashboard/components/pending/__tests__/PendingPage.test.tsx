/**
 * @jest-environment jsdom
 *
 * PendingPage: keyboard shortcuts, supervisor takeover and team filter
 * (Phase 8, P8-1).
 */
import { describe, it, expect, jest, beforeEach, beforeAll } from '@jest/globals';
import { render, screen, fireEvent, waitFor, act } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';

jest.mock('next-intl', () => ({
  useTranslations: () => (key: string, values?: Record<string, unknown>) =>
    values ? `${key}:${JSON.stringify(values)}` : key,
  useLocale: () => 'es',
}));
jest.mock('sonner', () => ({ toast: { success: jest.fn(), error: jest.fn() } }));

const apiGet = jest.fn<(url: string, cfg?: unknown) => Promise<{ data: unknown }>>();
const apiPost = jest.fn<(url: string, body?: unknown) => Promise<{ data: unknown }>>();
jest.mock('@/core/api/client', () => ({
  __esModule: true,
  default: {
    get: (url: string, cfg?: unknown) => apiGet(url, cfg),
    post: (url: string, body?: unknown) => apiPost(url, body),
  },
}));

const makeDecision = jest.fn<(id: string, decision: string, opts?: unknown) => Promise<unknown>>();
jest.mock('../../../services/agent-requests-api', () => ({
  agentRequestsApi: {
    makeDecision: (id: string, decision: string, opts?: unknown) => makeDecision(id, decision, opts),
    escalate: jest.fn(),
  },
}));

interface Ctx {
  isSupervisor: boolean;
  userId: string;
  agentProfileId: string;
}
let mockContext: Ctx;
jest.mock('../../../hooks/useAgentDashboard', () => ({
  useAgentDashboard: () => ({ context: mockContext }),
}));

interface Item {
  id: string;
  reference: string;
  workflowCode: string;
  assignedTo: string | null;
  assignedAgentName: string | null;
  escalatedAt?: string | null;
}
let mockItems: Item[];
jest.mock('../../../hooks/useEntityServiceRequests', () => ({
  useEntityServiceRequests: () => ({
    requests: mockItems,
    total: mockItems.length,
    totalPages: 1,
    currentPage: 1,
    isLoading: false,
    isError: false,
    refetch: jest.fn(),
  }),
}));

let mockPreviewStatus: string;
jest.mock('../../../hooks/useRequestPreview', () => ({
  useRequestPreview: (_entity: string, id: string | null) => ({
    data: id ? { id, reference: 'REF-1', status: mockPreviewStatus } : undefined,
    isLoading: false,
    isError: false,
  }),
}));

// Heavy children are out of scope: the page owns the shortcuts.
jest.mock('../RequestList', () => {
  const { createElement } = jest.requireActual<typeof import('react')>('react');
  return { RequestList: () => createElement('div', { 'data-testid': 'request-list' }) };
});
jest.mock('../RequestPreview', () => {
  const { createElement } = jest.requireActual<typeof import('react')>('react');
  return {
    RequestPreview: ({ data }: { data: { reference: string } }) =>
      createElement('div', { 'data-testid': 'preview' }, data.reference),
  };
});
jest.mock('../PreviewSkeleton', () => ({ PreviewSkeleton: () => null }));
jest.mock('../RequestListItem', () => ({ DEFAULT_LIST_COLUMNS: ['reference'] }));

// Loaded after the mocks are registered (SWC does not hoist jest.mock above
// ES imports when `jest` comes from @jest/globals; same pattern as treasury).
let PendingPage: typeof import('../PendingPage').PendingPage;
beforeAll(() => {
  ({ PendingPage } = require('../PendingPage'));
});

function renderPage() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <PendingPage entityCode={'CNEDOGE_PASAPORTE' as never} />
    </QueryClientProvider>,
  );
}

async function ready() {
  await screen.findByTestId('preview');
}

beforeEach(() => {
  jest.clearAllMocks();
  mockContext = { isSupervisor: false, userId: 'user-agent', agentProfileId: 'profile-agent' };
  mockItems = [
    { id: 'sr-1', reference: 'REF-1', workflowCode: 'WF', assignedTo: 'user-agent', assignedAgentName: 'Agent' },
  ];
  mockPreviewStatus = 'SUBMITTED';
  apiGet.mockResolvedValue({ data: [] });
  apiPost.mockResolvedValue({ data: { success: true } });
  makeDecision.mockResolvedValue({});
});

describe('PendingPage quick approve shortcut', () => {
  it('never approves on Ctrl+A (select all)', async () => {
    renderPage();
    await ready();
    fireEvent.keyDown(window, { key: 'a', ctrlKey: true });
    expect(screen.queryByRole('alertdialog')).toBeNull();
    expect(makeDecision).not.toHaveBeenCalled();
  });

  it("'a' only opens a confirmation; approving needs the explicit confirm", async () => {
    renderPage();
    await ready();
    fireEvent.keyDown(window, { key: 'a' });
    const dialog = await screen.findByRole('alertdialog');
    expect(makeDecision).not.toHaveBeenCalled();

    // A second 'a' while the dialog is open is ignored.
    fireEvent.keyDown(window, { key: 'a' });
    expect(makeDecision).not.toHaveBeenCalled();

    await act(async () => {
      fireEvent.click(screen.getByText('quickApprove.confirm'));
    });
    await waitFor(() => expect(makeDecision).toHaveBeenCalledTimes(1));
    expect(makeDecision.mock.calls[0][0]).toBe('sr-1');
    expect(makeDecision.mock.calls[0][1]).toBe('approve');
    expect(dialog.isConnected).toBe(false);
  });

  it('cancelling the confirmation approves nothing', async () => {
    renderPage();
    await ready();
    fireEvent.keyDown(window, { key: 'a' });
    await screen.findByRole('alertdialog');
    fireEvent.click(screen.getByText('quickApprove.cancel'));
    await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull());
    expect(makeDecision).not.toHaveBeenCalled();
  });

  it('ignores the shortcut on a request waiting for documents (buttons are read-only)', async () => {
    mockPreviewStatus = 'DOCUMENTS_REQUIRED';
    renderPage();
    await ready();
    fireEvent.keyDown(window, { key: 'a' });
    expect(screen.queryByRole('alertdialog')).toBeNull();
    expect(makeDecision).not.toHaveBeenCalled();
  });

  it('ignores the shortcut on an escalated request', async () => {
    mockItems[0].escalatedAt = '2026-12-24T10:00:00Z';
    renderPage();
    await ready();
    fireEvent.keyDown(window, { key: 'a' });
    expect(screen.queryByRole('alertdialog')).toBeNull();
    expect(makeDecision).not.toHaveBeenCalled();
  });
});

describe('PendingPage supervisor view', () => {
  beforeEach(() => {
    mockContext = { isSupervisor: true, userId: 'user-sup', agentProfileId: 'profile-sup' };
    mockItems = [
      { id: 'sr-9', reference: 'REF-9', workflowCode: 'WF', assignedTo: 'user-other', assignedAgentName: 'Other' },
    ];
  });

  it('takeover sends the supervisor agent_profile_id, not the user id', async () => {
    renderPage();
    await ready();
    await act(async () => {
      fireEvent.click(screen.getByText('teamView.takeover'));
    });
    await waitFor(() => expect(apiPost).toHaveBeenCalled());
    expect(apiPost).toHaveBeenCalledWith('/supervisor/requests/sr-9/reassign', {
      target_agent_id: 'profile-sup',
      reason: 'supervisor_takeover',
    });
  });

  it('loads every team agent for the filter, including those at full capacity', async () => {
    renderPage();
    await ready();
    await waitFor(() =>
      expect(apiGet).toHaveBeenCalledWith('/supervisor/agents', { params: { include_unavailable: true } }),
    );
  });
});
