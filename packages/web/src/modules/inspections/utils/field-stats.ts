/**
 * Field control statistics helpers (M6) — pure, unit-tested.
 */
import type { FieldStatsResponse, MissionFieldStatsResponse } from '../types'

export const STATS_PERIODS = [7, 30, 90, 365] as const
export type StatsPeriod = (typeof STATS_PERIODS)[number]

/** Rate in [0, 1] → "42%". */
export const pct = (rate: number | null | undefined): string =>
  `${Math.round((rate ?? 0) * 100)}%`

const iso = (d: Date) => d.toISOString().slice(0, 10)

/** Inclusive [from, to] window ending `today` (the backend caps at 366 days). */
export function periodRange(days: StatsPeriod, today: Date = new Date()): { date_from: string; date_to: string } {
  const to = new Date(Date.UTC(today.getFullYear(), today.getMonth(), today.getDate()))
  const from = new Date(to)
  from.setUTCDate(from.getUTCDate() - (days - 1))
  return { date_from: iso(from), date_to: iso(to) }
}

export type KpiTone = 'good' | 'warn' | 'bad' | 'neutral'

export interface StatsKpi {
  key: string
  value: string
  detail?: string
  tone: KpiTone
}

/** Higher is better: ≥ good → good, ≥ warn → warn, else bad. */
function tone(rate: number, good: number, warn: number): KpiTone {
  if (rate >= good) return 'good'
  if (rate >= warn) return 'warn'
  return 'bad'
}

/** KPI cards shared by the Statistics tab and the mission detail card. */
export function statsKpis(data: Pick<FieldStatsResponse | MissionFieldStatsResponse,
  'summary' | 'kpis' | 'targets' | 'field_cash'>): StatsKpi[] {
  const { summary: s, kpis: k, targets: t, field_cash: c } = data
  return [
    { key: 'inspections', value: String(s.inspections), detail: `${s.conforme} / ${s.non_conforme}`, tone: 'neutral' },
    {
      key: 'plan', value: t.due ? pct(t.completion_rate) : '—', detail: `${t.visited}/${t.due}`,
      tone: t.due ? tone(t.completion_rate, 0.9, 0.7) : 'neutral',
    },
    {
      key: 'offSite', value: String(s.off_site), detail: pct(k.off_site_rate),
      tone: s.off_site_unreviewed > 0 ? 'bad' : s.off_site > 0 ? 'warn' : 'good',
    },
    {
      key: 'evidence', value: pct(k.evidence_coverage), detail: `${s.photo_ok}/${s.photo_required}`,
      tone: tone(k.evidence_coverage, 1, 0.8),
    },
    { key: 'med', value: `${s.med_settled}/${s.med_issued}`, detail: pct(k.med_conversion_rate), tone: 'neutral' },
    { key: 'seals', value: `${s.seals_applied}/${s.seals_proposed}`, tone: 'neutral' },
    {
      key: 'cash', value: Math.round(c.booked_cash || 0).toLocaleString('fr-FR'), detail: `${c.sessions} · ${c.payments}`,
      tone: c.unremitted > 0 ? 'bad' : 'neutral',
    },
  ]
}

export const TONE_CLASS: Record<KpiTone, string> = {
  good: 'text-success-subtle-foreground',
  warn: 'text-warning-subtle-foreground',
  bad: 'text-destructive',
  neutral: 'text-foreground',
}

export const statsCsvName = (r: { date_from: string; date_to: string }) =>
  `estadisticas_campo_${r.date_from}_${r.date_to}.csv`
