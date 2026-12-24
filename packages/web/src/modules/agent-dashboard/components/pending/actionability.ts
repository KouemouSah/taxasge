/**
 * Pure rules shared by PendingPage (keyboard shortcuts) and RequestPreview
 * (action buttons), so a request the buttons treat as read-only can never be
 * decided through a shortcut either.
 *
 * @module agent-dashboard/components/pending/actionability
 */

import type { ActionType } from '../../services/agent-requests-api';

export interface ReadOnlyInput {
  action: ActionType;
  /** Service request status of the previewed request. */
  status?: string | null;
  /** Set while the request sits with a supervisor. */
  escalatedAt?: string | null;
}

/**
 * A request is read-only for the agent when it is history, when a supervisor
 * holds it (escalated) or while the citizen owes documents.
 */
export function isRequestReadOnly({ action, status, escalatedAt }: ReadOnlyInput): boolean {
  return (
    action === 'history' ||
    action === 'escalations' ||
    !!escalatedAt ||
    status === 'DOCUMENTS_REQUIRED'
  );
}

const EDITABLE_SELECTOR = 'input, textarea, select, [contenteditable=""], [contenteditable="true"]';
const OPEN_DIALOG_SELECTOR = '[role="dialog"], [role="alertdialog"]';

/**
 * Single-letter shortcuts fire only on a bare, deliberate key press: no
 * modifier (Ctrl+A is "select all", not "approve"), no auto-repeat, focus not
 * in an editable field and no dialog open on top of the page.
 */
export function isShortcutAllowed(e: KeyboardEvent, doc: Document = document): boolean {
  if (e.ctrlKey || e.metaKey || e.altKey || e.repeat) return false;
  const target = e.target;
  if (target instanceof Element && target.closest(EDITABLE_SELECTOR)) return false;
  return doc.querySelector(OPEN_DIALOG_SELECTOR) === null;
}

export interface TeamAgentOption {
  /** users.id: the list filter compares it with service_requests.assigned_to. */
  userId: string;
  name: string;
}

/**
 * GET /supervisor/agents returns a bare array of AgentListItem; `agent_id` is
 * the user id, `agent_profile_id` the profile id. The request list filters on
 * assigned_to (a user id), so the option value must be `agent_id`.
 */
export function toTeamAgentOptions(data: unknown): TeamAgentOption[] {
  if (!Array.isArray(data)) return [];
  return data
    .filter(
      (a): a is { agent_id: string; agent_name?: string | null } =>
        !!a && typeof a === 'object' && typeof (a as { agent_id?: unknown }).agent_id === 'string',
    )
    .map((a) => ({ userId: a.agent_id, name: a.agent_name || a.agent_id }));
}
