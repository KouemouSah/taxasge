/**
 * Equatorial Guinea phone numbers — the ONE client-side rule for a payment
 * phone, mirroring backend `app/core/phone.py::normalize_gq_phone`.
 *
 * National format: 9 digits starting with an operator prefix (222, 333, 551,
 * 555). Accepted inputs: the bare national number, or with +240 / 00240 / 240,
 * with spaces, dots, dashes or parentheses. Output: E.164 "+240XXXXXXXXX".
 *
 * Phone numbers are personal data: never log them (use `maskGqPhone`).
 */

const GQ_COUNTRY_CODE = '240';
const GQ_NATIONAL_RE = /^(222|333|551|555)\d{6}$/;
const SEPARATORS_RE = /[\s.\-()]/g;

/** E.164 `+240XXXXXXXXX`, or `null` when the input is not a GQ number. */
export function normalizeGqPhone(raw: string | null | undefined): string | null {
  if (raw == null) return null;
  let digits = String(raw).trim().replace(SEPARATORS_RE, '');
  if (digits.startsWith('+')) digits = digits.slice(1);
  else if (digits.startsWith('00')) digits = digits.slice(2);
  if (!/^\d+$/.test(digits)) return null;
  if (digits.length === 12 && digits.startsWith(GQ_COUNTRY_CODE)) digits = digits.slice(3);
  if (!GQ_NATIONAL_RE.test(digits)) return null;
  return `+${GQ_COUNTRY_CODE}${digits}`;
}

export function isValidGqPhone(raw: string | null | undefined): boolean {
  return normalizeGqPhone(raw) !== null;
}

/** `+240*****3456` — the only form of a phone that may be displayed in logs. */
export function maskGqPhone(raw: string | null | undefined): string {
  if (!raw) return '-';
  const digits = String(raw).replace(/\D/g, '');
  return digits.length >= 4 ? `+${GQ_COUNTRY_CODE}*****${digits.slice(-4)}` : '***';
}

/** Longest accepted input ("+240 222 123 456" / "00240-222-123-456"). */
export const GQ_PHONE_INPUT_MAX_LENGTH = 18;
