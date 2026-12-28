/**
 * Agent workload page (P8-6e): the edit form opens on the agent's saved
 * settings, which arrive after the first render. Before the fix it opened on
 * the defaults (10, available, empty lists) and saving overwrote the agent.
 */
import { describe, it, expect, jest, beforeEach } from '@jest/globals';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { NextIntlClientProvider } from 'next-intl';
import type { AbstractIntlMessages } from 'next-intl';
import fr from '../../../../../../../../../../messages/fr.json';

const mockMutate = jest.fn<(arg: unknown) => Promise<unknown>>();
const state: { workload: unknown; loading: boolean } = { workload: undefined, loading: true };

jest.mock('next/navigation', () => ({
  useParams: () => ({ id: 'profile-1' }),
  useRouter: () => ({ push: jest.fn(), back: jest.fn() }),
}));
jest.mock('@/hooks/use-toast', () => ({ useToast: () => ({ toast: jest.fn() }) }));
jest.mock('@/modules/agents-admin/components', () => ({ WorkloadStats: () => null }));
jest.mock('@/modules/agents-admin/hooks', () => ({
  useAgentProfile: () => ({ data: { id: 'profile-1', full_name: 'Agent Test' }, isLoading: false }),
  useAgentWorkload: () => ({ data: state.workload, isLoading: state.loading }),
  useUpdateAgentWorkload: () => ({ mutateAsync: mockMutate, isPending: false }),
}));

// SWC does not hoist jest.mock above ES imports: require after the mocks.
/* eslint-disable @typescript-eslint/no-var-requires */
const AgentWorkloadPage = require('../page').default;
/* eslint-enable @typescript-eslint/no-var-requires */

const saved = {
  id: 'w-1', current_assignments: 3, pending_declarations: 1, in_progress_declarations: 2,
  max_concurrent_assignments: 25, capacity_percentage: 12, workload_status: 'normal',
  availability: 'available', avg_daily_completions: 4, completion_rate_7d: 90,
  quality_score_avg: 4.5, success_rate: 95, deadline_compliance_rate: 98,
  active_specializations: ['IVA', 'IRPF'], preferred_declaration_types: ['MENSUAL'],
};

function ui() {
  return (
    <NextIntlClientProvider locale="fr" messages={fr as unknown as AbstractIntlMessages}>
      <AgentWorkloadPage />
    </NextIntlClientProvider>
  );
}

beforeEach(() => {
  mockMutate.mockReset();
  mockMutate.mockResolvedValue({ released_requests: 0, escalations_kept: 0, other_items_kept: 0 });
  state.workload = undefined;
  state.loading = true;
});

describe('AgentWorkloadPage', () => {
  it('edits and saves the loaded settings, not the defaults', async () => {
    const view = render(ui());
    // the workload arrives after the first render
    state.workload = saved;
    state.loading = false;
    view.rerender(ui());

    fireEvent.click(await screen.findByRole('button', { name: 'Modifier' }));
    const max = screen.getByRole('spinbutton') as HTMLInputElement;
    expect(max.value).toBe('25');

    fireEvent.click(screen.getByRole('button', { name: 'Enregistrer' }));
    await waitFor(() => expect(mockMutate).toHaveBeenCalledTimes(1));
    expect(mockMutate.mock.calls[0][0]).toMatchObject({
      profileId: 'profile-1',
      data: {
        max_concurrent_assignments: 25,
        availability: 'available',
        active_specializations: ['IVA', 'IRPF'],
        preferred_declaration_types: ['MENSUAL'],
      },
    });
  });
});
