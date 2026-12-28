/**
 * P8-6c — the bell shows the unread count, lists the notices when opened,
 * opening one marks it read and navigates, "mark all read" clears the badge.
 */
import { describe, it, expect, jest, beforeEach } from '@jest/globals';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { NextIntlClientProvider } from 'next-intl';
import type { AbstractIntlMessages } from 'next-intl';
import fr from '../../../../messages/fr.json';

const mockGet = jest.fn<(url: string, cfg?: unknown) => Promise<{ data: unknown }>>();
const mockPost = jest.fn<(url: string) => Promise<{ data: unknown }>>();
const mockPush = jest.fn();
jest.mock('@/core/api/client', () => ({
  __esModule: true,
  default: { get: (url: string, cfg?: unknown) => mockGet(url, cfg), post: (url: string) => mockPost(url) },
}));
jest.mock('next/navigation', () => ({ useRouter: () => ({ push: mockPush }) }));
jest.mock('@/modules/agent-dashboard/hooks', () => ({
  useAgentDashboard: () => ({ entityCode: 'CNEDOGE_PASAPORTE' }),
}));

// SWC does not hoist jest.mock above ES imports: require after the mocks.
/* eslint-disable @typescript-eslint/no-var-requires */
const { StaffNotificationBell } = require('../StaffNotificationBell');
/* eslint-enable @typescript-eslint/no-var-requires */

const assigned = {
  id: 'n-1', kind: 'request_assigned', service_request_id: 'sr-1',
  payload: { reference: 'PAS-2026-0001', actor_name: 'Ana' }, created_at: '2026-12-28T10:00:00Z', read_at: null,
};
const expired = {
  id: 'n-2', kind: 'escalation_expired', service_request_id: 'sr-2',
  payload: { reference: 'PAS-2026-0002', hours: 72 }, created_at: '2026-12-27T10:00:00Z',
  read_at: '2026-12-27T11:00:00Z',
};

let unread = 1;

function renderBell() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  render(
    <NextIntlClientProvider locale="fr" messages={fr as unknown as AbstractIntlMessages} timeZone="UTC"
                            now={new Date('2026-12-28T12:00:00Z')}>
      <QueryClientProvider client={qc}>
        <StaffNotificationBell />
      </QueryClientProvider>
    </NextIntlClientProvider>,
  );
}

beforeEach(() => {
  unread = 1;
  mockGet.mockReset();
  mockPost.mockReset();
  mockPush.mockReset();
  mockGet.mockImplementation(async (url: string) => {
    if (url.endsWith('/unread-count')) return { data: { count: unread } };
    return { data: { items: [assigned, expired], total: 2, unread } };
  });
  mockPost.mockImplementation(async () => {
    unread = 0;
    return { data: { updated: 1 } };
  });
});

describe('StaffNotificationBell', () => {
  it('shows the unread count and loads the list only when opened', async () => {
    renderBell();
    const bell = await screen.findByRole('button', { name: 'Notifications : 1 non lue(s)' });
    expect(bell.textContent).toContain('1');
    expect(mockGet).not.toHaveBeenCalledWith('/staff/notifications', expect.anything());

    fireEvent.click(bell);
    expect(await screen.findByText('Le dossier PAS-2026-0001 vous a été attribué')).toBeTruthy();
    expect(screen.getByText(/Votre escalade PAS-2026-0002 a expiré après 72 h/)).toBeTruthy();
  });

  it('opening a notice marks it read and goes to the request', async () => {
    renderBell();
    fireEvent.click(await screen.findByRole('button', { name: /Notifications/ }));
    fireEvent.click(await screen.findByText('Le dossier PAS-2026-0001 vous a été attribué'));
    await waitFor(() => expect(mockPost).toHaveBeenCalledWith('/staff/notifications/n-1/read'));
    expect(mockPush).toHaveBeenCalledWith('/fr/dashboard/agent/cnedoge-pasaporte/request/sr-1');
  });

  it('an already read notice is not marked again', async () => {
    renderBell();
    fireEvent.click(await screen.findByRole('button', { name: /Notifications/ }));
    fireEvent.click(await screen.findByText(/Votre escalade PAS-2026-0002/));
    expect(mockPush).toHaveBeenCalledWith('/fr/dashboard/agent/cnedoge-pasaporte/request/sr-2');
    await act(async () => { await new Promise((r) => setTimeout(r, 50)); });  // let a mutation start
    expect(mockPost).not.toHaveBeenCalled();
  });

  it('mark all read clears the badge', async () => {
    renderBell();
    fireEvent.click(await screen.findByRole('button', { name: 'Notifications : 1 non lue(s)' }));
    fireEvent.click(await screen.findByRole('button', { name: /Tout marquer lu/ }));
    await waitFor(() => expect(mockPost).toHaveBeenCalledWith('/staff/notifications/read-all'));
    expect(await screen.findByRole('button', { name: 'Notifications' })).toBeTruthy();
  });

  it('says so when there is nothing, and offers a retry on error', async () => {
    unread = 0;
    mockGet.mockImplementation(async (url: string) => {
      if (url.endsWith('/unread-count')) return { data: { count: 0 } };
      throw new Error('boom');
    });
    renderBell();
    fireEvent.click(await screen.findByRole('button', { name: 'Notifications' }));
    expect(await screen.findByText('Impossible de charger les notifications')).toBeTruthy();
    mockGet.mockImplementation(async (url: string) =>
      url.endsWith('/unread-count') ? { data: { count: 0 } } : { data: { items: [], total: 0, unread: 0 } });
    fireEvent.click(screen.getByRole('button', { name: 'Réessayer' }));
    expect(await screen.findByText('Aucune notification')).toBeTruthy();
  });
});
