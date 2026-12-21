/** Pure helpers of the licence payment journey (mobile) — mirror the backend rules. */
import { isValidGqPhone } from '@modules/payments/utils/gq-phone';
import { phoneRequiredFor, providerChoiceComplete } from '@modules/payments/utils/payment-flow';
import type {
  RequestPaymentMethodInfo,
  RoutedPaymentMethod,
} from '@modules/payments/types/payments.types';

/** One GQ phone rule for the whole app (backend `app/core/phone.py`). */
export { isValidGqPhone };

/** Counter payment offered by the licence screens (QR slip at the Treasury). */
export const COUNTER_METHOD = 'cash' as const;
const MANUAL_METHODS = new Set(['cash', 'check']);

/**
 * Electronic methods to offer: only those of `payment_methods` (F6b — a
 * method appears only when a provider is ready). No list → none offered.
 */
export function electronicMethods(
  methods: RequestPaymentMethodInfo[] | null | undefined,
): RequestPaymentMethodInfo[] {
  return (methods ?? []).filter((m) => !MANUAL_METHODS.has(m.code));
}

export function findElectronicMethod(
  methods: RequestPaymentMethodInfo[] | null | undefined,
  code: string | null,
): RequestPaymentMethodInfo | undefined {
  return code ? electronicMethods(methods).find((m) => m.code === code) : undefined;
}

export function methodLabel(m: RequestPaymentMethodInfo, lang: Lang): string {
  return lang === 'fr' ? m.label_fr : lang === 'en' ? m.label_en : m.label_es;
}

/**
 * Cash always; an electronic method only when offered (`routed`), with its
 * wallet chosen when several serve it and a valid phone when the serving
 * wallet pushes an approval request.
 */
export function canSubmitMethod(
  method: string | null,
  phone: string,
  routed?: RoutedPaymentMethod,
  providerCode?: string | null,
): boolean {
  if (!method) return false;
  if (method === COUNTER_METHOD) return true;
  if (!routed) return false;
  if (!providerChoiceComplete(routed, providerCode)) return false;
  return !phoneRequiredFor(routed, providerCode) || isValidGqPhone(phone);
}

/** Backend split_equal: whole francs, the last tranche takes the remainder. */
export function splitEqual(total: number, count: number): number[] {
  if (count <= 0) return [];
  const base = Math.floor(total / count);
  const out = Array.from({ length: count }, () => base);
  out[count - 1] = Math.round((total - base * (count - 1)) * 100) / 100;
  return out;
}

export function formatXAF(n: number): string {
  return n.toLocaleString('es-GQ', { maximumFractionDigits: 0 }) + ' XAF';
}

/** ISO date → DD/MM/YYYY without timezone drift. */
export function formatDay(iso: string | null | undefined): string {
  if (!iso) return '—';
  const [y, m, d] = iso.slice(0, 10).split('-');
  return y && m && d ? `${d}/${m}/${y}` : iso;
}

export type Lang = 'es' | 'fr' | 'en';
export function toLang(lang: string): Lang {
  return lang === 'fr' ? 'fr' : lang === 'en' ? 'en' : 'es';
}

/** Error code + localized message from a backend error body. */
export function apiErrorMessage(e: unknown, lang: string, fallback: string): string {
  const data = (e as { response?: { data?: { detail?: unknown } } })?.response?.data;
  const detail = (data?.detail ?? data) as Record<string, unknown> | string | undefined;
  if (typeof detail === 'string') return detail;
  if (detail && typeof detail === 'object') {
    const key = `message_${toLang(lang)}`;
    const msg = detail[key] ?? detail.message_es ?? detail.message;
    if (typeof msg === 'string') return msg;
  }
  return fallback;
}
