import { describe, it, expect } from '@jest/globals';
import fr from '../../../../messages/fr.json';
import { notificationHref, notificationMessage } from '../notification-view';
import type { StaffNotification } from '../api';

function n(kind: StaffNotification['kind'], payload: StaffNotification['payload'] = {}): StaffNotification {
  return { id: 'n1', kind, service_request_id: 'sr-1', payload: { reference: 'PAS-1', ...payload },
           created_at: '2026-12-28T10:00:00Z', read_at: null };
}

describe('notificationMessage', () => {
  it.each([
    [n('escalation_created'), 'escalationCreated'],
    [n('request_assigned'), 'requestAssigned'],
    [n('request_assigned', { escalated: true }), 'escalationAssignedToYou'],
    [n('request_assigned', { escalated: true, returned: true }), 'escalationReturned'],
    [n('escalation_decided', { decision: 'approve' }), 'escalationApproved'],
    [n('escalation_decided', { decision: 'reject' }), 'escalationRejected'],
    [n('escalation_decided', { decision: 'assigned' }), 'escalationAssigned'],
    [n('escalation_expired', { hours: 72 }), 'escalationExpired'],
  ])('%# picks a message that exists', (notice, key) => {
    const msg = notificationMessage(notice);
    expect(msg.key).toBe(key);
    expect((fr.staffNotifications.text as Record<string, string>)[key]).toBeTruthy();
    expect(msg.values.reference).toBe('PAS-1');
  });
});

describe('notificationHref', () => {
  it('sends a new escalation to the supervisor list, filtered on the file', () => {
    expect(notificationHref(n('escalation_created'), { locale: 'fr', entityCode: 'X' }))
      .toBe('/fr/dashboard/supervisor/escalations/pending?search=PAS-1');
  });

  it("opens the request in the agent's workspace", () => {
    expect(notificationHref(n('request_assigned'), { locale: 'es', entityCode: 'CNEDOGE_PASAPORTE' }))
      .toBe('/es/dashboard/agent/cnedoge-pasaporte/request/sr-1');
  });

  it('has no link without a workspace or a request', () => {
    expect(notificationHref(n('escalation_expired'), { locale: 'fr', entityCode: null })).toBeNull();
    expect(notificationHref({ ...n('request_assigned'), service_request_id: null },
                            { locale: 'fr', entityCode: 'DGT' })).toBeNull();
  });
});
