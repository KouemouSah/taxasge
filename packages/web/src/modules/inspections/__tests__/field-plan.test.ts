/**
 * Weekly control plan board (M7).
 */
import { describe, it, expect } from '@jest/globals'
import { agentDayBlock, buildBoard, canApprove, cellKey, isoWeekday, mondayOf, shiftWeek } from '../utils/field-plan'
import type { PlanDraft, PlanItem } from '../types'

const item = (over: Partial<PlanItem>): PlanItem => ({
  id: 'i', license_id: 'l', company_id: 'c', company_name: 'Co', address: null, city_name: null,
  zone_code: null, license_status: 'open', agent_id: 'a1', agent_name: 'A', planned_date: '2027-03-15',
  planned_order: 1, risk_score: 40, risk_level: 'medium', risk_reasons: [], carried_over: false,
  added_manually: false, removed: false, ...over,
})

const draft = (items: PlanItem[], status: PlanDraft['status'] = 'draft'): PlanDraft => ({
  id: 'd', entity_location_id: 'loc', site_name: 'Malabo', week_start: '2027-03-15',
  days: ['2027-03-15', '2027-03-16', '2027-03-17', '2027-03-18', '2027-03-19', '2027-03-20', '2027-03-21'],
  status, generated_by: 'job', summary: {}, approved_at: null, updated_at: null,
  agents: [{ agent_id: 'a1', agent_name: 'A', working_days: [1, 2, 3, 4, 5], absent_days: ['2027-03-16'], busy_days: ['2027-03-17'] }],
  items, missions: [],
})

describe('field plan board', () => {
  it('iso weekday', () => {
    expect(isoWeekday('2027-03-15')).toBe(1)
    expect(isoWeekday('2027-03-21')).toBe(7)
  })

  it('groups items per agent and day, ordered; unassigned and removed apart', () => {
    const b = buildBoard(draft([
      item({ id: '1', planned_order: 2 }),
      item({ id: '2', planned_order: 1 }),
      item({ id: '3', agent_id: null, risk_score: 10 }),
      item({ id: '4', planned_date: null, risk_score: 90 }),
      item({ id: '5', removed: true }),
    ]))
    expect(b.cells[cellKey('a1', '2027-03-15')].map((i) => i.id)).toEqual(['2', '1'])
    expect(b.unassigned.map((i) => i.id)).toEqual(['4', '3'])
    expect(b.removed.map((i) => i.id)).toEqual(['5'])
    expect(b.days).toHaveLength(5) // weekend hidden when nobody works it
  })

  it('agent day blocks', () => {
    const a = draft([]).agents[0]
    expect(agentDayBlock(a, '2027-03-15')).toBeNull()
    expect(agentDayBlock(a, '2027-03-16')).toBe('absent')
    expect(agentDayBlock(a, '2027-03-17')).toBe('busy')
    expect(agentDayBlock(a, '2027-03-20')).toBe('off')
  })

  it('approval needs every kept company placed', () => {
    expect(canApprove(draft([item({})]))).toBe(true)
    expect(canApprove(draft([item({}), item({ id: 'x', agent_id: null })]))).toBe(false)
    expect(canApprove(draft([item({}), item({ id: 'x', agent_id: null, removed: true })]))).toBe(true)
    expect(canApprove(draft([]))).toBe(false)
    expect(canApprove(draft([item({})], 'approved'))).toBe(false)
  })

  it('week helpers', () => {
    expect(mondayOf(new Date(2027, 2, 17))).toBe('2027-03-15')
    expect(mondayOf(new Date(2027, 2, 21))).toBe('2027-03-15')
    expect(shiftWeek('2027-03-15', 1)).toBe('2027-03-22')
    expect(shiftWeek('2027-01-04', -1)).toBe('2026-12-28')
  })
})
