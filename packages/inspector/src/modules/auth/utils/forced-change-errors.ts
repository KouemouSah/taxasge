/**
 * Mandatory password change (backend migration 338): backend error_code → i18n key.
 * Backend TranslatedException messages are server-side Spanish, so the client
 * translates from the stable ERR_* code. ERR_PASSWORD_CHANGE_SESSION_EXPIRED is
 * not mapped: the screen sends the agent back to sign-in instead.
 */
const FORCED_CHANGE_ERROR_KEYS: Readonly<Record<string, string>> = {
  ERR_INVALID_VERIFICATION: 'auth.forcedChange.invalidCode',
  ERR_WEAK_PASSWORD: 'auth.forcedChange.weakPassword',
  ERR_PASSWORD_REUSED: 'auth.forcedChange.reusedPassword',
  ERR_TOO_MANY_ATTEMPTS: 'auth.forcedChange.tooManyAttempts',
};

export function forcedChangeErrorKey(code: string | undefined): string | undefined {
  return code ? FORCED_CHANGE_ERROR_KEYS[code] : undefined;
}
