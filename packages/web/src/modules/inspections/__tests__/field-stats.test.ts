import { describe, it, expect } from '@jest/globals'
import { pct, periodRange, statsCsvName, statsKpis } from '../utils/field-stats'
import es from '../../../../messages/es.json'
import fr from '../../../../messages/fr.json'
import en from '../../../../messages/en.json'

const base = {
  summary: {
    inspections: 10, conforme: 6, non_conforme: 4, in_progress: 0, med_issued: 4, med_settled: 1,
    seals_proposed: 1, seals_applied: 0, off_site: 2, off_site_unreviewed: 0, photo_required: 4,
    photo_ok: 4, collections: 3, collected_amount: 150000,
  },
  kpis: { off_site_rate: 0.2, evidence_coverage: 1, med_conversion_rate: 0.25, seal_rate: 0, non_conformity_rate: 0.4 },
  targets: { total: 12, due: 12, visited: 9, missed: 3, pending: 0, completion_rate: 0.75 },
  field_cash: {
    sessions: 2, payments: 3, expected_cash: 150000, booked_cash: 150000, unremitted: 0,
    with_variance: 0, avg_remittance_hours: 5, max_remittance_hours: 9,
  },
}

describe('field-stats helpers (M6)', () => {
  it('formats rates', () => {
    expect(pct(0.756)).toBe('76%')
    expect(pct(null)).toBe('0%')
  })

  it('builds an inclusive period window', () => {
    expect(periodRange(30, new Date(2026, 11, 20))).toEqual({ date_from: '2026-11-21', date_to: '2026-12-20' })
    expect(periodRange(7, new Date(2026, 0, 3))).toEqual({ date_from: '2025-12-28', date_to: '2026-01-03' })
    expect(statsCsvName({ date_from: '2026-11-21', date_to: '2026-12-20' })).toBe('estadisticas_campo_2026-11-21_2026-12-20.csv')
  })

  it('derives KPI cards with tones', () => {
    const k = Object.fromEntries(statsKpis(base).map((x) => [x.key, x]))
    expect(k.plan).toMatchObject({ value: '75%', detail: '9/12', tone: 'warn' })
    expect(k.offSite).toMatchObject({ value: '2', tone: 'warn' })
    expect(k.evidence.tone).toBe('good')
    expect(k.med.value).toBe('1/4')
    expect(k.cash.tone).toBe('neutral')
  })

  it('flags unreviewed off-site visits, unremitted cash and missing photos', () => {
    const k = Object.fromEntries(statsKpis({
      ...base,
      summary: { ...base.summary, off_site_unreviewed: 1, photo_ok: 2 },
      kpis: { ...base.kpis, evidence_coverage: 0.5 },
      field_cash: { ...base.field_cash, unremitted: 1 },
    }).map((x) => [x.key, x]))
    expect(k.offSite.tone).toBe('bad')
    expect(k.evidence.tone).toBe('bad')
    expect(k.cash.tone).toBe('bad')
  })

  it('shows no plan rate when nothing was planned', () => {
    const k = statsKpis({ ...base, targets: { ...base.targets, total: 0, due: 0, visited: 0, completion_rate: 0 } })
    expect(k.find((x) => x.key === 'plan')).toMatchObject({ value: '—', tone: 'neutral' })
  })

  it('has every label in es/fr/en', () => {
    const keys = statsKpis(base).map((x) => x.key)
    type Messages = { fieldPlanning: { tabs: Record<string, string> }; fieldStats: { kpi: Record<string, string>; col: Record<string, string> } }
    const all = [es, fr, en] as unknown as Messages[]
    for (const m of all) {
      expect(m.fieldPlanning.tabs.stats).toBeTruthy()
      for (const key of keys) expect(m.fieldStats.kpi[key]).toBeTruthy()
      expect(Object.keys(m.fieldStats.col).sort()).toEqual(Object.keys(all[0].fieldStats.col).sort())
    }
  })
})
