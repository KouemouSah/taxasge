/** Pure helpers of the licence payment journey (mobile) — mirror the backend rules. */

/** Same rule as the backend: 9 digits, optionally prefixed by +240 / 240. */
export function isValidGqPhone(phone: string): boolean {
  return /^(\+?240)?\d{9}$/.test(phone.replace(/[\s\-()]/g, ''));
}

export function canSubmitMethod(method: string | null, phone: string): boolean {
  if (!method) return false;
  return method !== 'mobile_money' || isValidGqPhone(phone);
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
