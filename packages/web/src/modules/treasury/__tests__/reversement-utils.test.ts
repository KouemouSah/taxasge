/**
 * Pure helpers of the reversement screens (F3): UI mirrors of the API rules.
 */
import { describe, it, expect } from '@jest/globals';
import {
  MAX_PROOF_BYTES,
  REVERSEMENT_ERROR_CODES,
  blockedReason,
  choiceAllowed,
  isInherited,
  isKnownEvent,
  beneficiaryOptions,
  isMockAccount,
  liveAmount,
  liveCount,
  missingAccount,
  periodError,
  policyChoice,
  previousMonth,
  proofError,
  reversementErrorCode,
  valueDateBounds,
  valueDateValid,
} from '../utils/reversement';
import fr from '../../../../messages/fr.json';
import es from '../../../../messages/es.json';
import en from '../../../../messages/en.json';

const TODAY = new Date(2026, 11, 21); // 2026-12-21

describe('previousMonth', () => {
  it('returns the whole previous month', () => {
    expect(previousMonth(TODAY)).toEqual({ start: '2026-11-01', end: '2026-11-30' });
  });
  it('crosses the year in January', () => {
    expect(previousMonth(new Date(2027, 0, 3))).toEqual({ start: '2026-12-01', end: '2026-12-31' });
  });
});

describe('periodError (validate_period)', () => {
  it('accepts a closed period', () => {
    expect(periodError('2026-11-01', '2026-11-30', TODAY)).toBeNull();
  });
  it('refuses an end before the start', () => {
    expect(periodError('2026-11-30', '2026-11-01', TODAY)).toBe('INVALID_PERIOD');
  });
  it('refuses a malformed date', () => {
    expect(periodError('2026-13-01', '2026-11-30', TODAY)).toBe('INVALID_PERIOD');
  });
  it('refuses a period not closed (end = today)', () => {
    expect(periodError('2026-12-01', '2026-12-21', TODAY)).toBe('PERIOD_NOT_CLOSED');
  });
  it('refuses more than 366 days', () => {
    expect(periodError('2025-01-01', '2026-11-30', TODAY)).toBe('PERIOD_TOO_LONG');
  });
});

describe('value date', () => {
  it('bounds = [period_end, today+5] when the period end is recent', () => {
    expect(valueDateBounds('2026-11-30', TODAY)).toEqual({ min: '2026-11-30', max: '2026-12-26' });
  });
  it('floor = today-60 for an old period', () => {
    expect(valueDateBounds('2026-01-31', TODAY).min).toBe('2026-10-22');
  });
  it('validates against the bounds', () => {
    expect(valueDateValid('2026-12-20', '2026-11-30', TODAY)).toBe(true);
    expect(valueDateValid('2026-11-29', '2026-11-30', TODAY)).toBe(false);
    expect(valueDateValid('2026-12-27', '2026-11-30', TODAY)).toBe(false);
    expect(valueDateValid('', '2026-11-30', TODAY)).toBe(false);
  });
});

describe('proofError', () => {
  const file = (name: string, type: string, size: number) => ({ name, type, size });
  it('requires a file', () => {
    expect(proofError(null)).toBe('PROOF_REQUIRED');
    expect(proofError(file('a.pdf', 'application/pdf', 0))).toBe('PROOF_REQUIRED');
  });
  it('accepts PDF / PNG / JPEG', () => {
    expect(proofError(file('a.pdf', 'application/pdf', 10))).toBeNull();
    expect(proofError(file('a.png', 'image/png', 10))).toBeNull();
    expect(proofError(file('a.JPG', '', 10))).toBeNull();
  });
  it('refuses other types', () => {
    expect(proofError(file('a.docx', 'application/msword', 10))).toBe('PROOF_TYPE_NOT_ALLOWED');
  });
  it('refuses more than 5 MB', () => {
    expect(proofError(file('a.pdf', 'application/pdf', MAX_PROOF_BYTES + 1))).toBe('PROOF_TOO_LARGE');
    expect(proofError(file('a.pdf', 'application/pdf', MAX_PROOF_BYTES))).toBeNull();
  });
});

describe('isMockAccount', () => {
  it('detects MOCK- numbers and the API flag', () => {
    expect(isMockAccount('MOCK-AYTO-0001')).toBe(true);
    expect(isMockAccount(' mock-x ')).toBe(true);
    expect(isMockAccount('•••• 1234', true)).toBe(true);
    expect(isMockAccount('•••• 1234', false)).toBe(false);
    expect(isMockAccount(null)).toBe(false);
  });
});

describe('blockedReason (four eyes)', () => {
  it('explains a submitted batch the approver prepared', () => {
    expect(blockedReason({ status: 'submitted', permissions: ['cancel'] }, true)).toBe('fourEyesApprove');
  });
  it('explains an executed batch the approver executed', () => {
    expect(blockedReason({ status: 'executed', permissions: ['transfer_order'] }, true)).toBe('fourEyesConfirm');
  });
  it('says nothing when the action is allowed or the user is no approver', () => {
    expect(blockedReason({ status: 'submitted', permissions: ['approve', 'return'] }, true)).toBeNull();
    expect(blockedReason({ status: 'submitted', permissions: [] }, false)).toBeNull();
    expect(blockedReason({ status: 'draft', permissions: [] }, true)).toBeNull();
  });
});

describe('error codes', () => {
  it('maps known codes only', () => {
    expect(reversementErrorCode('FOUR_EYES')).toBe('FOUR_EYES');
    expect(reversementErrorCode(' SHARES_CHANGED ')).toBe('SHARES_CHANGED');
    expect(reversementErrorCode('Something else')).toBeNull();
    expect(reversementErrorCode(undefined)).toBeNull();
  });
  it.each([
    ['fr', fr],
    ['es', es],
    ['en', en],
  ])('every code is translated in %s', (_lang, messages) => {
    const codes = (messages as { treasury: { reversements: { errors: { codes: Record<string, string> } } } }).treasury
      .reversements.errors.codes;
    for (const code of REVERSEMENT_ERROR_CODES) expect(codes[code]).toEqual(expect.any(String));
  });
  it('the nav entry is translated', () => {
    for (const m of [fr, es, en]) {
      expect((m as { treasury: { nav: Record<string, string> } }).treasury.nav.reversements).toEqual(expect.any(String));
    }
  });
});

describe('policies', () => {
  const row = { own_policy: null, effective_policy: 'transfer' as const, has_account: false };
  it('inherit when no own policy', () => {
    expect(policyChoice(row)).toBe('inherit');
    expect(isInherited(row)).toBe(true);
    expect(policyChoice({ own_policy: 'state_budget' })).toBe('state_budget');
  });
  it('warns on transfer without account', () => {
    expect(missingAccount(row)).toBe(true);
    expect(missingAccount({ ...row, has_account: true })).toBe(false);
    expect(missingAccount({ effective_policy: 'state_budget', has_account: false })).toBe(false);
  });
  it('the Treasury can never be set to transfer', () => {
    expect(choiceAllowed('TESORO', 'transfer')).toBe(false);
    expect(choiceAllowed('TESORO', 'inherit')).toBe(true);
    expect(choiceAllowed('AYUNTAMIENTO', 'transfer')).toBe(true);
  });
});

describe('misc', () => {
  it('liveCount / liveAmount sum draft + submitted + approved of the summary', () => {
    const c = (count: number, amount = 0) => ({ count, amount });
    const summary = {
      by_status: { draft: c(1, 10), submitted: c(2, 20), approved: c(3, 30), executed: c(9, 90), confirmed: c(4), cancelled: c(5) },
    };
    expect(liveCount(summary)).toBe(6);
    expect(liveAmount(summary)).toBe(60);
  });
  it('beneficiary options: transfer policies first, else pending pairs', () => {
    const policies = [
      { entity_code: 'CAMARA_COMERCIO', name: 'Cámara', effective_policy: 'transfer' as const },
      { entity_code: 'MINISTERIO', name: 'Ministerio', effective_policy: 'state_budget' as const },
      { entity_code: 'AYUNTAMIENTO', name: 'Ayuntamiento', effective_policy: 'transfer' as const },
    ];
    const pending = [{ beneficiary_entity_code: 'X', beneficiary_name: 'X' }];
    expect(beneficiaryOptions(policies, pending)).toEqual([
      { code: 'AYUNTAMIENTO', name: 'Ayuntamiento' },
      { code: 'CAMARA_COMERCIO', name: 'Cámara' },
    ]);
    expect(beneficiaryOptions(undefined, [...pending, ...pending])).toEqual([{ code: 'X', name: 'X' }]);
  });
  it('knows the service event actions', () => {
    expect(isKnownEvent('returned')).toBe(true);
    expect(isKnownEvent('whatever')).toBe(false);
  });
});
