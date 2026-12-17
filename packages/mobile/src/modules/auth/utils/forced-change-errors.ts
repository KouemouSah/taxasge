/**
 * Mandatory password change (backend migration 338): backend error_code → i18n key.
 * Backend TranslatedException messages are server-side Spanish, so the client
 * translates from the stable ERR_* code instead.
 */
export function forcedChangeErrorKey(code: string | undefined, fallback: string): string {
  switch (code) {
    case 'ERR_INVALID_VERIFICATION': return 'auth.forcedChange.invalidCode';
    case 'ERR_WEAK_PASSWORD': return 'auth.forcedChange.weakPassword';
    case 'ERR_PASSWORD_REUSED': return 'auth.forcedChange.reusedPassword';
    case 'ERR_PASSWORD_CHANGE_SESSION_EXPIRED': return 'auth.forcedChange.sessionExpired';
    case 'ERR_TOO_MANY_ATTEMPTS': return 'auth.forcedChange.tooManyAttempts';
    default: return fallback;
  }
}
