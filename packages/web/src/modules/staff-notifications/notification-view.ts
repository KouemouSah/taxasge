/**
 * What a staff notification says and where it leads. The backend stores
 * display data only; the text comes from messages (staffNotifications.*).
 */
import type { StaffNotification } from './api';

/** Message key under staffNotifications.text and its parameters. */
export function notificationMessage(n: StaffNotification): { key: string; values: Record<string, string | number> } {
  const p = n.payload ?? {};
  const values = {
    reference: p.reference ?? '—',
    actor: p.actor_name ?? '',
    assignee: p.assignee_name ?? '',
    reason: p.reason ?? '',
    hours: p.hours ?? 0,
  };
  switch (n.kind) {
    case 'escalation_created':
      return { key: 'escalationCreated', values };
    case 'request_assigned':
      if (p.returned) return { key: 'escalationReturned', values };
      return { key: p.escalated ? 'escalationAssignedToYou' : 'requestAssigned', values };
    case 'escalation_decided':
      if (p.decision === 'approve') return { key: 'escalationApproved', values };
      if (p.decision === 'reject') return { key: 'escalationRejected', values };
      return { key: 'escalationAssigned', values };
    case 'escalation_expired':
      return { key: 'escalationExpired', values };
    default:
      return { key: 'unknown', values };
  }
}

/** Page to open: the supervisor's escalation list for a new escalation,
 *  the request in the agent's workspace otherwise. */
export function notificationHref(
  n: StaffNotification,
  { locale, entityCode }: { locale: string; entityCode?: string | null },
): string | null {
  if (n.kind === 'escalation_created') {
    const q = n.payload?.reference ? `?search=${encodeURIComponent(n.payload.reference)}` : '';
    return `/${locale}/dashboard/supervisor/escalations/pending${q}`;
  }
  if (!n.service_request_id || !entityCode) return null;
  const entityPath = entityCode.toLowerCase().replace(/_/g, '-');
  return `/${locale}/dashboard/agent/${entityPath}/request/${n.service_request_id}`;
}
