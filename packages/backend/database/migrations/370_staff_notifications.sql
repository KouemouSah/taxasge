-- =============================================================================
-- Migration 370: in-app notifications for staff (P8-6c)
-- =============================================================================
-- Agents and supervisors had no in-app notice: an escalation reached the
-- supervisors only through the list they happened to open, an agent learned
-- of a reassignment from the queue, and the agent who escalated never heard
-- of the decision. notification_log is the delivery log of citizen messages
-- (send status, provider ids, analytics indexes), not an inbox read per user.
--
-- One row per recipient and event, written by request_transitions in the
-- transaction of the transition itself (no notice without the change, no
-- change without the notice). The header bell polls the unread count, served
-- by the partial index; read rows are purged after 30 days, any row after 90
-- (scheduler job staff-notifications-cleanup).
--
-- Idempotent.
-- =============================================================================

BEGIN;

CREATE TABLE IF NOT EXISTS staff_notifications (
    id                 UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id            UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind               VARCHAR(40) NOT NULL,
    service_request_id UUID REFERENCES service_requests(id) ON DELETE CASCADE,
    payload            JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    read_at            TIMESTAMPTZ,
    CONSTRAINT staff_notifications_kind_check CHECK (kind IN (
        'escalation_created',   -- to the supervisors who can handle it
        'request_assigned',     -- to the agent a request was deliberately given to
        'escalation_decided',   -- to the agent who escalated: approved / rejected / assigned
        'escalation_expired'    -- to the agent who escalated: SLA expired, back to dispatch
    ))
);

-- the list, newest first, per user
CREATE INDEX IF NOT EXISTS idx_staff_notifications_user_created
    ON staff_notifications (user_id, created_at DESC);
-- the bell's unread count
CREATE INDEX IF NOT EXISTS idx_staff_notifications_user_unread
    ON staff_notifications (user_id) WHERE read_at IS NULL;
-- the retention purge
CREATE INDEX IF NOT EXISTS idx_staff_notifications_created
    ON staff_notifications (created_at);

COMMENT ON TABLE staff_notifications IS
    'In-app notices to agents and supervisors, written with the request transition (P8-6c).';
COMMENT ON COLUMN staff_notifications.payload IS
    'Display data: reference, workflow_code, decision, actor_name; the text is rendered by the client in its locale.';

COMMIT;
