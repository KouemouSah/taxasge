/**
 * Mandatory password change — mobile schema, error mapping and i18n parity.
 */
import { forcedPasswordChangeSchema } from '@modules/auth/validations/auth-schemas';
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

  it.each(['12345', '1234567', '12a456', ' 123456'])('rejects the code %p', (code) => {
    expect(issues({ ...VALID, verification_code: code })).toContain('auth.forcedChange.invalidCode');
  });

  it.each([
    ['Sh0rt!', 'auth.passwordRequirements.minLength'],
    ['no-upper-0!', 'auth.passwordRequirements.uppercase'],
    ['NO-LOWER-0!', 'auth.passwordRequirements.lowercase'],
    ['No-Digits-!', 'auth.passwordRequirements.digit'],
    ['NoSpecial00', 'auth.passwordRequirements.special'],
  ])('rejects the weak password %p', (pwd, key) => {
    expect(issues({ ...VALID, new_password: pwd, confirm_password: pwd })).toContain(key);
  });

  it('rejects a confirmation that does not match', () => {
    expect(issues({ ...VALID, confirm_password: 'New-Passw0rd?' })).toContain('auth.passwordMismatch');
  });
});

describe('forcedChangeErrorKey', () => {
  it.each([
    ['ERR_INVALID_VERIFICATION', 'auth.forcedChange.invalidCode'],
    ['ERR_WEAK_PASSWORD', 'auth.forcedChange.weakPassword'],
    ['ERR_PASSWORD_REUSED', 'auth.forcedChange.reusedPassword'],
    ['ERR_PASSWORD_CHANGE_SESSION_EXPIRED', 'auth.forcedChange.sessionExpired'],
    ['ERR_TOO_MANY_ATTEMPTS', 'auth.forcedChange.tooManyAttempts'],
  ])('maps %s', (code, key) => {
    expect(forcedChangeErrorKey(code, 'fallback')).toBe(key);
  });

  it('falls back for unknown or missing codes', () => {
    expect(forcedChangeErrorKey('ERR_SOMETHING_ELSE', 'errors.serverError')).toBe('errors.serverError');
    expect(forcedChangeErrorKey(undefined, 'errors.network')).toBe('errors.network');
  });
});

describe('extractApiError error code', () => {
  const axiosError = (data: unknown, status = 400) => ({
    isAxiosError: true,
    response: { status, data, headers: {} },
  });

  it('prefers the backend error_code over the legacy code field', () => {
    const err = extractApiError(axiosError({ detail: 'x', error_code: 'ERR_WEAK_PASSWORD', code: 'old' }));
    expect(err.code).toBe('ERR_WEAK_PASSWORD');
  });

  it('keeps the legacy code field for older endpoints', () => {
    expect(extractApiError(axiosError({ detail: 'x', code: 'LEGACY' })).code).toBe('LEGACY');
  });

  it('flags 401 as an auth error', () => {
    expect(extractApiError(axiosError({ detail: 'expired' }, 401)).isAuthError).toBe(true);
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

  it('defines every key the error mapping can return', () => {
    for (const code of [
      'ERR_INVALID_VERIFICATION', 'ERR_WEAK_PASSWORD', 'ERR_PASSWORD_REUSED',
      'ERR_PASSWORD_CHANGE_SESSION_EXPIRED', 'ERR_TOO_MANY_ATTEMPTS',
    ]) {
      const key = forcedChangeErrorKey(code, '').replace('auth.forcedChange.', '');
      expect(referenceKeys).toContain(key);
    }
  });

  it('keeps the {{email}} placeholder in codeSentTo', () => {
    for (const lang of Object.keys(locales)) {
      expect(locales[lang].auth.forcedChange.codeSentTo).toContain('{{email}}');
    }
  });
});
