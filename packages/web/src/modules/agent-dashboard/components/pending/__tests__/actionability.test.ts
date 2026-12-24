/**
 * @jest-environment jsdom
 */
import { describe, it, expect, afterEach } from '@jest/globals';
import { isRequestReadOnly, isShortcutAllowed, toTeamAgentOptions } from '../actionability';

function keydown(init: KeyboardEventInit, target?: Element): KeyboardEvent {
  const e = new KeyboardEvent('keydown', { key: 'a', bubbles: true, ...init });
  if (target) Object.defineProperty(e, 'target', { value: target });
  return e;
}

describe('isRequestReadOnly', () => {
  it('lets the agent decide a plain pending request', () => {
    expect(isRequestReadOnly({ action: 'pending', status: 'SUBMITTED', escalatedAt: null })).toBe(false);
  });

  it.each([
    ['history', { action: 'history' as const, status: 'SUBMITTED' }],
    ['escalations view', { action: 'escalations' as const, status: 'SUBMITTED' }],
    ['escalated request', { action: 'pending' as const, status: 'SUBMITTED', escalatedAt: '2026-12-24T10:00:00Z' }],
    ['waiting for documents', { action: 'pending' as const, status: 'DOCUMENTS_REQUIRED' }],
  ])('is read-only for %s', (_label, input) => {
    expect(isRequestReadOnly(input)).toBe(true);
  });
});

describe('isShortcutAllowed', () => {
  afterEach(() => {
    document.body.replaceChildren();
  });

  it('accepts a bare key press on the page', () => {
    expect(isShortcutAllowed(keydown({}, document.body))).toBe(true);
  });

  it.each([
    ['Ctrl', { ctrlKey: true }],
    ['Meta', { metaKey: true }],
    ['Alt', { altKey: true }],
    ['auto-repeat', { repeat: true }],
  ])('rejects %s', (_label, init) => {
    expect(isShortcutAllowed(keydown(init, document.body))).toBe(false);
  });

  it.each(['input', 'textarea', 'select'])('rejects a key typed in a <%s>', (tag) => {
    const el = document.createElement(tag);
    document.body.appendChild(el);
    expect(isShortcutAllowed(keydown({}, el))).toBe(false);
  });

  it('rejects a key typed inside a contenteditable region', () => {
    const editor = document.createElement('div');
    editor.setAttribute('contenteditable', 'true');
    const inner = document.createElement('span');
    editor.appendChild(inner);
    document.body.appendChild(editor);
    expect(isShortcutAllowed(keydown({}, inner))).toBe(false);
  });

  it.each(['dialog', 'alertdialog'])('rejects any key while a %s is open', (role) => {
    const dlg = document.createElement('div');
    dlg.setAttribute('role', role);
    document.body.appendChild(dlg);
    expect(isShortcutAllowed(keydown({}, document.body))).toBe(false);
  });
});

describe('toTeamAgentOptions', () => {
  it('reads the bare array from GET /supervisor/agents and keys options by user id', () => {
    const payload = [
      { agent_profile_id: 'profile-1', agent_id: 'user-1', agent_name: 'Ana' },
      { agent_profile_id: 'profile-2', agent_id: 'user-2', agent_name: null },
    ];
    expect(toTeamAgentOptions(payload)).toEqual([
      { userId: 'user-1', name: 'Ana' },
      { userId: 'user-2', name: 'user-2' },
    ]);
  });

  it('returns no option for a non-array payload (the old { agents } read)', () => {
    expect(toTeamAgentOptions({ agents: [{ agent_id: 'user-1' }] })).toEqual([]);
    expect(toTeamAgentOptions(undefined)).toEqual([]);
  });

  it('skips malformed rows', () => {
    expect(toTeamAgentOptions([null, {}, { agent_id: 42 }, { agent_id: 'u' }])).toEqual([
      { userId: 'u', name: 'u' },
    ]);
  });
});
