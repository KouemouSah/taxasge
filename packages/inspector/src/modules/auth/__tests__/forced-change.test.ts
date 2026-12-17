/**
 * Mandatory password change — inspector schema, error mapping and i18n parity.
 */
import { PASSWORD_RULES, forcedPasswordChangeSchema } from '@modules/auth/validations/auth-schemas';
import { forcedChangeErrorKey } from '@modules/auth/utils/forced-change-errors';
import { extractApiError } from '@core/api/errors';
import en from '@core/i18n/locales/en.json';
import es from '@core/i18n/locales/es.json';
import fr from '@core/i18n/locales/fr.json';

const VALID = {
  verification_code: '123456',
  new_password: 'New-Passw0rd!',
  confirm_password: 'New-Passw0rd!',
};

function issues(input: Record<string, string>): string[] {
  const parsed = forcedPasswordChangeSchema.safeParse(input);
  return parsed.success ? [] : parsed.error.issues.map((i) => i.message);
}

describe('forcedPasswordChangeSchema', () => {
  it('accepts a 6-digit code with a strong, confirmed password', () => {
    expect(issues(VALID)).toEqual([]);
  });

  it.each(['12345', '1234567', '12a456'])('rejects the code %p', (code) => {
    expect(issues({ ...VALID, verification_code: code })).toContain('auth.forcedChange.invalidCode');
  });

  it.each(['Sh0rt!', 'no-upper-0!', 'NO-LOWER-0!', 'No-Digits-!', 'NoSpecial00'])(
    'rejects the weak password %p',
    (pwd) => {
      expect(issues({ ...VALID, new_password: pwd, confirm_password: pwd })).toContain(
        'auth.forcedChange.weakPassword',
      );
    },
  );

  it('rejects passwords longer than 128 characters', () => {
    const long = `Aa1!${'x'.repeat(125)}`;
    expect(issues({ ...VALID, new_password: long, confirm_password: long }).length).toBeGreaterThan(0);
  });

  it('rejects a confirmation that does not match', () => {
    expect(issues({ ...VALID, confirm_password: 'New-Passw0rd?' })).toContain('auth.forcedChange.mismatch');
  });

  it('exposes one checklist rule per requirement, all met by a valid password', () => {
    expect(PASSWORD_RULES.map((r) => r.key)).toEqual([
      'ruleLength', 'ruleUpper', 'ruleLower', 'ruleDigit', 'ruleSpecial',
    ]);
    expect(PASSWORD_RULES.every((r) => r.test(VALID.new_password))).toBe(true);
  });
});

describe('forcedChangeErrorKey', () => {
  it.each([
    ['ERR_INVALID_VERIFICATION', 'auth.forcedChange.invalidCode'],
    ['ERR_WEAK_PASSWORD', 'auth.forcedChange.weakPassword'],
    ['ERR_PASSWORD_REUSED', 'auth.forcedChange.reusedPassword'],
    ['ERR_TOO_MANY_ATTEMPTS', 'auth.forcedChange.tooManyAttempts'],
  ])('maps %s', (code, key) => {
    expect(forcedChangeErrorKey(code)).toBe(key);
  });

  it('leaves session expiry and unknown codes to the caller', () => {
    expect(forcedChangeErrorKey('ERR_PASSWORD_CHANGE_SESSION_EXPIRED')).toBeUndefined();
    expect(forcedChangeErrorKey('ERR_OTHER')).toBeUndefined();
    expect(forcedChangeErrorKey(undefined)).toBeUndefined();
  });
});

describe('extractApiError error code', () => {
  const axiosError = (data: unknown) => ({ isAxiosError: true, response: { status: 400, data, headers: {} } });

  it('prefers the backend error_code over the legacy code field', () => {
    expect(extractApiError(axiosError({ detail: 'x', error_code: 'ERR_WEAK_PASSWORD', code: 'old' })).code)
      .toBe('ERR_WEAK_PASSWORD');
  });

  it('keeps the legacy code field for older endpoints', () => {
    expect(extractApiError(axiosError({ detail: 'x', code: 'LEGACY' })).code).toBe('LEGACY');
  });
});

describe('auth.forcedChange translations', () => {
  const locales = { en, es, fr } as Record<string, { auth: { forcedChange: Record<string, string> } }>;
  const referenceKeys = Object.keys(locales.fr.auth.forcedChange).sort();

  it.each(Object.keys(locales))('%s has every key, none empty', (lang) => {
    const block = locales[lang].auth.forcedChange;
    expect(Object.keys(block).sort()).toEqual(referenceKeys);
    for (const value of Object.values(block)) expect(value.trim()).not.toBe('');
  });

  it('defines every checklist rule and every mapped error', () => {
    for (const rule of PASSWORD_RULES) expect(referenceKeys).toContain(rule.key);
    for (const code of ['ERR_INVALID_VERIFICATION', 'ERR_WEAK_PASSWORD', 'ERR_PASSWORD_REUSED', 'ERR_TOO_MANY_ATTEMPTS']) {
      expect(referenceKeys).toContain(forcedChangeErrorKey(code)!.replace('auth.forcedChange.', ''));
    }
  });
});
