/**
 * Staff notifications (P8-6c): the caller's own in-app notices
 * (backend app/modules/staff_notifications).
 */
import apiClient from '@/core/api/client';

export type StaffNotificationKind =
  | 'escalation_created'
  | 'request_assigned'
  | 'escalation_decided'
  | 'escalation_expired';

export interface StaffNotification {
  id: string;
  kind: StaffNotificationKind;
  service_request_id: string | null;
  payload: {
    reference?: string;
    workflow_code?: string;
    reason?: string;
    actor_name?: string;
    assignee_name?: string;
    decision?: 'approve' | 'reject' | 'assigned';
    new_status?: string;
    escalated?: boolean;
    returned?: boolean;
    hours?: number;
  };
  created_at: string;
  read_at: string | null;
}

export interface StaffNotificationPage {
  items: StaffNotification[];
  total: number;
  unread: number;
}

const BASE = '/staff/notifications';

export const staffNotificationsApi = {
  list: async (params: { unreadOnly?: boolean; limit?: number; offset?: number } = {}) =>
    (
      await apiClient.get<StaffNotificationPage>(BASE, {
        params: { unread_only: params.unreadOnly ?? false, limit: params.limit ?? 20, offset: params.offset ?? 0 },
      })
    ).data,
  unreadCount: async () => (await apiClient.get<{ count: number }>(`${BASE}/unread-count`)).data.count,
  markRead: async (id: string) => (await apiClient.post<{ updated: number }>(`${BASE}/${id}/read`)).data,
  markAllRead: async () => (await apiClient.post<{ updated: number }>(`${BASE}/read-all`)).data,
};
