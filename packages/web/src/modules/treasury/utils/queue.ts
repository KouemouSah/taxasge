/**
 * Pure helpers of the counter queue (scan input, lease timing, API errors).
 * Kept free of React so they are unit-tested in isolation.
 */

/** Prefix of the QR printed on the manual payment slip (backend payment_slip_service). */
export const SLIP_QR_PREFIX = 'FACILPAY|';

/** Lease is renewed automatically when less than this remains. */
export const LEASE_RENEW_THRESHOLD_MS = 2 * 60 * 1000;

export type ScanKind = 'qr' | 'reference' | 'empty';

export interface ScanInput {
  kind: ScanKind;
  /** Value sent to POST /treasury/queue/lookup (`q`). */
  query: string;
}

/**
 * Normalise what a USB/Bluetooth scanner or a person typed.
 *
 * Scanners in keyboard-wedge mode may add CR/LF or tabs and sometimes send the
 * prefix in lower case when the keyboard layout differs. The QR payload is
 * passed through whole: the backend verifies its HMAC token, the browser never
 * trusts the reference inside it.
 */
export function parseScanInput(raw: string | null | undefined): ScanInput {
  const value = (raw ?? '').replace(/[\r\n\t]+/g, '').trim();
  if (!value) return { kind: 'empty', query: '' };
  if (value.toUpperCase().startsWith(SLIP_QR_PREFIX)) {
    return { kind: 'qr', query: SLIP_QR_PREFIX + value.slice(SLIP_QR_PREFIX.length) };
  }
  return { kind: 'reference', query: value };
}

/** Milliseconds left on a lease (0 when expired or unknown). */
export function leaseRemainingMs(expiresAt: string | null | undefined, now: number = Date.now()): number {
  if (!expiresAt) return 0;
  const end = new Date(expiresAt).getTime();
  if (Number.isNaN(end)) return 0;
  return Math.max(0, end - now);
}

/** Renew while the lease is still alive but about to lapse. */
export function shouldRenewLease(remainingMs: number, threshold: number = LEASE_RENEW_THRESHOLD_MS): boolean {
  return remainingMs > 0 && remainingMs < threshold;
}

/** "mm:ss" countdown. */
export function formatCountdown(ms: number): string {
  const total = Math.max(0, Math.ceil(ms / 1000));
  const minutes = Math.floor(total / 60);
  const seconds = total % 60;
  return `${String(minutes).padStart(2, '0')}:${String(seconds).padStart(2, '0')}`;
}

/** HTTP status of an axios-style error, or null. */
export function errorStatus(error: unknown): number | null {
  const status = (error as { response?: { status?: unknown } } | null)?.response?.status;
  return typeof status === 'number' ? status : null;
}

/** Human-readable `detail` of an API error (string or `{message}`), or null. */
export function errorDetail(error: unknown): string | null {
  const detail = (error as { response?: { data?: { detail?: unknown } } } | null)?.response?.data?.detail;
  if (typeof detail === 'string') return detail;
  if (detail && typeof detail === 'object') {
    const message = (detail as { message?: unknown; message_es?: unknown }).message
      ?? (detail as { message_es?: unknown }).message_es;
    if (typeof message === 'string') return message;
  }
  return null;
}

/** Hours since creation (SLA aging shown in the list). */
export function hoursSince(iso: string | null | undefined, now: number = Date.now()): number | null {
  if (!iso) return null;
  const start = new Date(iso).getTime();
  if (Number.isNaN(start)) return null;
  return Math.max(0, (now - start) / 3_600_000);
}
