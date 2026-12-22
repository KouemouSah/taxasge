/**
 * Pure helpers of the bank deposit / reconciliation screens (F4): UI mirrors
 * of the API rules, error-code mapping and i18n completeness.
 */
import { describe, it, expect } from '@jest/globals';
import {
  BANK_ERROR_CODES,
  MAX_SLIP_BYTES,
  MAX_STATEMENT_BYTES,
  bankErrorCode,
  carriedByPayload,
  defaultAccountId,
  SELF_CARRIER,
  depositGap,
  eventText,
  groupSessionsByEntity,
  isKnownDepositEvent,
  lineActions,
  lineDirection,
  lineOverdue,
  liveDepositCount,
  malaboDate,
  matchTypesFor,
  selectionTotal,
  slipDateBounds,
  slipDateValid,
  slipFileError,
  slipPdfAvailable,
  statementFileError,
  toggleSession,
} from '../utils/bank';
import type { EligibleSession } from '../types/bank';
import fr from '../../../../messages/fr.json';
import es from '../../../../messages/es.json';
import en from '../../../../messages/en.json';

const session = (id: string, entity: string, amount: number): EligibleSession => ({
  id,
  session_number: `CS-${id}`,
  entity_code: entity,
  kind: 'counter',
  business_date: '2026-12-20',
  booked_at: '2026-12-20T18:00:00+00:00',
  is_historical: false,
  counted: true,
  agent_name: 'Agent',
  amount,
});

describe('bankErrorCode', () => {
  it('maps the stable codes of bank_routes and the services', () => {
    expect(bankErrorCode('FOUR_EYES')).toBe('FOUR_EYES');
    expect(bankErrorCode(' SESSION_ALREADY_IN_DEPOSIT ')).toBe('SESSION_ALREADY_IN_DEPOSIT');
    expect(bankErrorCode('STATEMENT_BALANCE_MISMATCH')).toBe('STATEMENT_BALANCE_MISMATCH');
    expect(bankErrorCode('TARGET_ALREADY_MATCHED')).toBe('TARGET_ALREADY_MATCHED');
  });
  it('groups the parser malformed codes and unknown STATEMENT_* codes', () => {
    expect(bankErrorCode('STATEMENT_MALFORMED_61')).toBe('STATEMENT_MALFORMED');
    expect(bankErrorCode('STATEMENT_MALFORMED_XML')).toBe('STATEMENT_MALFORMED');
    expect(bankErrorCode('STATEMENT_SOMETHING_NEW')).toBe('STATEMENT_INVALID');
  });
  it('returns null for free text', () => {
    expect(bankErrorCode('Internal Server Error')).toBeNull();
    expect(bankErrorCode(undefined)).toBeNull();
    expect(bankErrorCode('')).toBeNull();
  });
});

type Tree = { [k: string]: string | Tree };
function leaves(tree: Tree, prefix = ''): string[] {
  return Object.entries(tree).flatMap(([k, v]) => (typeof v === 'string' ? [`${prefix}${k}`] : leaves(v, `${prefix}${k}.`)));
}
const treasury = (m: unknown) => (m as { treasury: Record<string, Tree> }).treasury;

describe('i18n', () => {
  it.each([
    ['fr', fr],
    ['es', es],
    ['en', en],
  ])('every bank error code is translated in %s', (_lang, messages) => {
    const codes = (treasury(messages).bank as { errors: { codes: Record<string, string> } }).errors.codes;
    for (const code of BANK_ERROR_CODES) expect(codes[code]).toEqual(expect.any(String));
  });
  it.each(['bank', 'deposits', 'bankReconciliation'])('fr and en have exactly the es keys of treasury.%s', (block) => {
    const ref = leaves(treasury(es)[block] as Tree).sort();
    expect(ref.length).toBeGreaterThan(50);
    expect(leaves(treasury(fr)[block] as Tree).sort()).toEqual(ref);
    expect(leaves(treasury(en)[block] as Tree).sort()).toEqual(ref);
  });
  it('the menu entries of migration 364 are translated', () => {
    for (const m of [fr, es, en]) {
      const nav = treasury(m).nav as Record<string, string>;
      expect(nav.deposits).toEqual(expect.any(String));
      expect(nav.bankReconciliation).toEqual(expect.any(String));
    }
  });
});

describe('slip date (deposit_service.send)', () => {
  // 2026-12-22 10:00 in Malabo (UTC+1)
  const now = new Date('2026-12-22T09:00:00Z');
  it('Malabo calendar date, not the UTC one', () => {
    expect(malaboDate('2026-12-21T23:30:00Z')).toBe('2026-12-22');
    expect(malaboDate('not a date')).toBeNull();
  });
  it('bounds = [prepared day - 1, today]', () => {
    expect(slipDateBounds('2026-12-20T08:00:00Z', now)).toEqual({ min: '2026-12-19', max: '2026-12-22' });
  });
  it('validates against the bounds', () => {
    expect(slipDateValid('2026-12-19', '2026-12-20T08:00:00Z', now)).toBe(true);
    expect(slipDateValid('2026-12-22', '2026-12-20T08:00:00Z', now)).toBe(true);
    expect(slipDateValid('2026-12-18', '2026-12-20T08:00:00Z', now)).toBe(false);
    expect(slipDateValid('2026-12-23', '2026-12-20T08:00:00Z', now)).toBe(false);
    expect(slipDateValid('', '2026-12-20T08:00:00Z', now)).toBe(false);
  });
});

describe('files', () => {
  const file = (name: string, type: string, size: number) => ({ name, type, size });
  it('slip scan: required, PDF/PNG/JPEG, 5 MB', () => {
    expect(slipFileError(null)).toBe('DOCUMENT_REQUIRED');
    expect(slipFileError(file('a.pdf', 'application/pdf', 0))).toBe('DOCUMENT_REQUIRED');
    expect(slipFileError(file('a.pdf', 'application/pdf', 10))).toBeNull();
    expect(slipFileError(file('a.JPEG', '', 10))).toBeNull();
    expect(slipFileError(file('a.docx', 'application/msword', 10))).toBe('DOCUMENT_TYPE_NOT_ALLOWED');
    expect(slipFileError(file('a.pdf', 'application/pdf', MAX_SLIP_BYTES + 1))).toBe('DOCUMENT_TOO_LARGE');
  });
  it('statement: not empty, 5 MB (format detected by the API)', () => {
    expect(statementFileError(null)).toBe('EMPTY');
    expect(statementFileError({ size: 0 })).toBe('EMPTY');
    expect(statementFileError({ size: MAX_STATEMENT_BYTES })).toBeNull();
    expect(statementFileError({ size: MAX_STATEMENT_BYTES + 1 })).toBe('FILE_TOO_LARGE');
  });
});

describe('deposit preparation (one entity)', () => {
  const sessions = [session('1', 'TESORO', 100), session('2', 'AYUNTAMIENTO', 50), session('3', 'TESORO', 25)];
  it('groups by entity with the total', () => {
    const groups = groupSessionsByEntity(sessions);
    expect(groups.map((g) => [g.entity_code, g.sessions.map((s) => s.id), g.amount])).toEqual([
      ['AYUNTAMIENTO', ['2'], 50],
      ['TESORO', ['1', '3'], 125],
    ]);
  });
  it('toggle never keeps a session of another entity', () => {
    const tesoro = groupSessionsByEntity(sessions)[1];
    expect(toggleSession(tesoro, ['1', '3'], '1')).toEqual(['3']);
    expect(toggleSession(tesoro, ['3'], '1')).toEqual(['1', '3']);
    // an id of AYUNTAMIENTO is refused and stale foreign ids are dropped
    expect(toggleSession(tesoro, ['2', '3'], '2')).toEqual(['3']);
    expect(toggleSession(tesoro, ['2'], '1')).toEqual(['1']);
  });
  it('sums only the selected sessions of the group', () => {
    const tesoro = groupSessionsByEntity(sessions)[1];
    expect(selectionTotal(tesoro, ['3', '2'])).toBe(25);
  });
  it('default account: usable primary, else first usable, never a refused MOCK', () => {
    const mockPrimary = { id: 'm', usable: false, is_primary_collection: true };
    const real = { id: 'r', usable: true, is_primary_collection: false };
    expect(defaultAccountId([mockPrimary, real])).toBe('r');
    expect(defaultAccountId([real, { id: 'p', usable: true, is_primary_collection: true }])).toBe('p');
    expect(defaultAccountId([mockPrimary])).toBe('');
  });

  it('carrier: the "self" choice lets the API default to the preparer', () => {
    expect(carriedByPayload(SELF_CARRIER)).toBeNull();
    expect(carriedByPayload('')).toBeNull();
    expect(carriedByPayload('u-42')).toBe('u-42');
  });
});

describe('deposit detail', () => {
  it('slip PDF follows permissions, never for a cancelled deposit', () => {
    expect(slipPdfAvailable({ permissions: ['slip_pdf'], status: 'prepared' })).toBe(true);
    expect(slipPdfAvailable({ permissions: ['slip_pdf'], status: 'cancelled' })).toBe(false);
    expect(slipPdfAvailable({ permissions: [], status: 'confirmed' })).toBe(false);
  });
  it('live count = prepared + in transit + discrepancy', () => {
    const c = (count: number) => ({ count, amount: 0 });
    expect(
      liveDepositCount({ by_status: { prepared: c(1), in_transit: c(2), discrepancy: c(3), confirmed: c(9), cancelled: c(9) } }),
    ).toBe(6);
  });
  it('event text and gap', () => {
    expect(eventText({ reason: 'Bank closed today' })).toBe('Bank closed today');
    expect(eventText({ slip_number: 'BOR-1', slip_sha256: 'x' })).toBe('BOR-1');
    expect(eventText({ sessions: 2 })).toBeNull();
    expect(depositGap({ expected_amount: 1000, confirmed_amount: 900 })).toBe(-100);
    expect(depositGap({ expected_amount: 1000, confirmed_amount: null })).toBeNull();
    expect(isKnownDepositEvent('resolved')).toBe(true);
    expect(isKnownDepositEvent('whatever')).toBe(false);
  });
});

describe('statement lines', () => {
  it('direction and candidate types follow the sign', () => {
    expect(lineDirection({ amount: -5 })).toBe('debit');
    expect(lineDirection({ amount: 5 })).toBe('credit');
    expect(matchTypesFor({ amount: 5 })).toEqual(['deposit', 'gateway']);
    expect(matchTypesFor({ amount: -5 })).toEqual(['reversement']);
  });
  it('actions: unmatched → all, matched → dispute only, closed → none', () => {
    expect(lineActions({ match_status: 'unmatched' })).toEqual(['match', 'ignore', 'dispute']);
    expect(lineActions({ match_status: 'matched' })).toEqual(['dispute']);
    expect(lineActions({ match_status: 'ignored' })).toEqual([]);
    expect(lineActions({ match_status: 'disputed' })).toEqual([]);
  });
  it('overdue only when unmatched beyond the delay', () => {
    expect(lineOverdue({ match_status: 'unmatched', age_days: 8 }, 7)).toBe(true);
    expect(lineOverdue({ match_status: 'unmatched', age_days: 7 }, 7)).toBe(false);
    expect(lineOverdue({ match_status: 'matched', age_days: 30 }, 7)).toBe(false);
  });
});
