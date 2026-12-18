/** Shared formatting for the licence payment journey (web). */

export type Lang = 'es' | 'fr' | 'en'

export function toLang(locale: string): Lang {
  return locale === 'fr' ? 'fr' : locale === 'en' ? 'en' : 'es'
}

/** XAF has no minor unit: whole francs, locale-grouped. */
export function formatXAF(amount: number): string {
  return new Intl.NumberFormat('es-GQ', {
    style: 'decimal',
    minimumFractionDigits: 0,
    maximumFractionDigits: 0,
  }).format(amount)
}

/** ISO date (YYYY-MM-DD) → localized short date, timezone-safe. */
export function formatDay(iso: string | null | undefined, locale: string): string {
  if (!iso) return '—'
  const [y, m, d] = iso.slice(0, 10).split('-').map(Number)
  if (!y || !m || !d) return iso
  return new Intl.DateTimeFormat(locale, { day: '2-digit', month: 'short', year: 'numeric', timeZone: 'UTC' })
    .format(new Date(Date.UTC(y, m - 1, d)))
}
