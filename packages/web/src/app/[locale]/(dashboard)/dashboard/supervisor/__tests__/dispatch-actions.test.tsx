/**
 * P8-6b — supervisor dispatch actions: the buttons follow the permissions the
 * API returns, the rebalance result is listed, a 409 (another run holds the
 * lock) is a warning, and a dispatch failure can be retried.
 */
import { describe, it, expect, jest, beforeEach } from '@jest/globals';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { NextIntlClientProvider } from 'next-intl';
import type { AbstractIntlMessages } from 'next-intl';
import fr from '../../../../../../../messages/fr.json';

const mockGet = jest.fn<(url: string) => Promise<{ data: unknown }>>();
const mockPost = jest.fn<(url: string) => Promise<{ data: unknown }>>();
const mockToast = { success: jest.fn(), warning: jest.fn(), error: jest.fn() };
jest.mock('@/core/api/client', () => ({
  __esModule: true,
  default: { get: (url: string) => mockGet(url), post: (url: string) => mockPost(url) },
}));
jest.mock('sonner', () => ({ toast: mockToast }));

// SWC does not hoist jest.mock above ES imports: require after the mocks.
/* eslint-disable @typescript-eslint/no-var-requires */
const { DispatchActions } = require('../team/workload/DispatchActions');
/* eslint-enable @typescript-eslint/no-var-requires */

const failure = {
  id: 'dl-1', service_request_id: 'sr-1', request_reference: 'PAS-2026-0001',
  workflow_code: 'PASAPORTE_NUEVO', entity_code: 'CNEDOGE', retry_count: 5, max_retries: 5,
  last_error: 'No eligible agent', updated_at: '2026-12-28T10:00:00Z',
};

function page(over: Record<string, unknown> = {}) {
  return { items: [failure], total: 1, can_retry: true, can_rebalance: true, ...over };
}

function renderActions(onRebalanced = jest.fn()) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  render(
    <NextIntlClientProvider locale="fr" messages={fr as unknown as AbstractIntlMessages}>
      <QueryClientProvider client={qc}>
        <DispatchActions onRebalanced={onRebalanced} />
      </QueryClientProvider>
    </NextIntlClientProvider>,
  );
  return onRebalanced;
}

beforeEach(() => {
  mockGet.mockReset();
  mockPost.mockReset();
  Object.values(mockToast).forEach((f) => f.mockReset());
});

describe('DispatchActions', () => {
  it('shows nothing the caller may not use', async () => {
    mockGet.mockResolvedValue({ data: page({ items: [], total: 0, can_rebalance: false }) });
    renderActions();
    await waitFor(() => expect(mockGet).toHaveBeenCalledWith('/supervisor/dead-letters'));
    expect(screen.queryByRole('button', { name: /Rééquilibrer/ })).toBeNull();
    expect(screen.queryByRole('button', { name: /Échecs de répartition/ })).toBeNull();
  });

  it('rebalances after confirmation and lists the moves', async () => {
    mockGet.mockResolvedValue({ data: page() });
    mockPost.mockResolvedValue({
      data: {
        reassignments_made: 1, message: 'ok',
        details: [{ from_agent_name: 'Ana', to_agent_name: 'Luis', request_id: 'sr-9', workflow_code: 'DNI_NUEVO' }],
      },
    });
    const onRebalanced = renderActions();
    fireEvent.click(await screen.findByRole('button', { name: /^Rééquilibrer$/ }));
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Rééquilibrer maintenant' }));
    });
    expect(mockPost).toHaveBeenCalledWith('/supervisor/workload/rebalance');
    expect(await screen.findByText('1 dossier(s) déplacé(s)')).toBeTruthy();
    expect(screen.getByText('Ana → Luis')).toBeTruthy();
    expect(onRebalanced).toHaveBeenCalled();
  });

  it('a 409 means another rebalance is running: warning, no result', async () => {
    mockGet.mockResolvedValue({ data: page() });
    mockPost.mockRejectedValue({ isAxiosError: true, response: { status: 409, data: { detail: 'busy' } } });
    const onRebalanced = renderActions();
    fireEvent.click(await screen.findByRole('button', { name: /^Rééquilibrer$/ }));
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Rééquilibrer maintenant' }));
    });
    await waitFor(() => expect(mockToast.warning).toHaveBeenCalled());
    expect(mockToast.error).not.toHaveBeenCalled();
    expect(onRebalanced).not.toHaveBeenCalled();
  });

  it('lists the dispatch failures and retries one', async () => {
    mockGet.mockResolvedValue({ data: page() });
    mockPost.mockResolvedValue({ data: { message: 'Item reset' } });
    renderActions();
    fireEvent.click(await screen.findByRole('button', { name: /Échecs de répartition/ }));
    expect(screen.getByText('PAS-2026-0001')).toBeTruthy();
    expect(screen.getByText('No eligible agent')).toBeTruthy();
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Réessayer PAS-2026-0001' }));
    });
    expect(mockPost).toHaveBeenCalledWith('/supervisor/dead-letters/dl-1/retry');
    await waitFor(() => expect(mockToast.success).toHaveBeenCalled());
    await waitFor(() => expect(mockGet).toHaveBeenCalledTimes(2));
  });

  it('says so once the last failure is retried (dialog left open)', async () => {
    mockGet.mockResolvedValueOnce({ data: page() }).mockResolvedValue({ data: page({ items: [], total: 0 }) });
    mockPost.mockResolvedValue({ data: { message: 'Item reset' } });
    renderActions();
    fireEvent.click(await screen.findByRole('button', { name: /Échecs de répartition/ }));
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Réessayer PAS-2026-0001' }));
    });
    expect(await screen.findByText('Plus aucun échec de répartition.')).toBeTruthy();
  });

  it('hides retry without the permission', async () => {
    mockGet.mockResolvedValue({ data: page({ can_retry: false }) });
    renderActions();
    fireEvent.click(await screen.findByRole('button', { name: /Échecs de répartition/ }));
    expect(screen.getByText('PAS-2026-0001')).toBeTruthy();
    expect(screen.queryByRole('button', { name: /Réessayer PAS/ })).toBeNull();
  });
});
