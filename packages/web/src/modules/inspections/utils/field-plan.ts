/**
 * Weekly control plan board helpers (M7) — pure, unit-tested.
 */
import type { PlanAgent, PlanDraft, PlanItem, RiskLevel } from '../types'

export const cellKey = (agentId: string, day: string) => `${agentId}|${day}`

export interface PlanBoard {
  /** agent|day → items ordered by planned_order */
  cells: Record<string, PlanItem[]>
  /** kept items without agent or day (must be placed before approval) */
  unassigned: PlanItem[]
  removed: PlanItem[]
  /** days shown as columns: the week days someone can work */
  days: string[]
}

/** ISO weekday (Mon = 1) of a YYYY-MM-DD date, timezone-safe. */
export function isoWeekday(day: string): number {
  const d = new Date(`${day}T12:00:00Z`).getUTCDay()
  return d === 0 ? 7 : d
}

export function buildBoard(draft: PlanDraft): PlanBoard {
  const cells: Record<string, PlanItem[]> = {}
  const unassigned: PlanItem[] = []
  const removed: PlanItem[] = []
  for (const item of draft.items) {
    if (item.removed) removed.push(item)
    else if (!item.agent_id || !item.planned_date) unassigned.push(item)
    else (cells[cellKey(item.agent_id, item.planned_date)] ??= []).push(item)
  }
  Object.values(cells).forEach((list) => list.sort((a, b) => a.planned_order - b.planned_order))
  unassigned.sort((a, b) => b.risk_score - a.risk_score)
  const workDays = new Set(draft.agents.flatMap((a) => a.working_days))
  const days = draft.days.filter(
    (d) => workDays.has(isoWeekday(d)) || draft.items.some((i) => i.planned_date === d),
  )
  return { cells, unassigned, removed, days }
}

/** Why an agent cannot take companies that day, or null if they can. */
export function agentDayBlock(agent: PlanAgent, day: string): 'off' | 'absent' | 'busy' | null {
  if (agent.absent_days.includes(day)) return 'absent'
  if (agent.busy_days.includes(day)) return 'busy'
  if (!agent.working_days.includes(isoWeekday(day))) return 'off'
  return null
}

export function riskBadgeVariant(level: RiskLevel): 'destructive' | 'default' | 'secondary' {
  return level === 'high' ? 'destructive' : level === 'medium' ? 'default' : 'secondary'
}

/** Approval is possible once every kept company has an agent and a day. */
export function canApprove(draft: PlanDraft): boolean {
  const kept = draft.items.filter((i) => !i.removed)
  return draft.status === 'draft' && kept.length > 0 && kept.every((i) => i.agent_id && i.planned_date)
}

export function mondayOf(d: Date): string {
  const date = new Date(Date.UTC(d.getFullYear(), d.getMonth(), d.getDate()))
  const day = date.getUTCDay()
  date.setUTCDate(date.getUTCDate() - (day === 0 ? 6 : day - 1))
  return date.toISOString().slice(0, 10)
}

export function shiftWeek(weekStart: string, weeks: number): string {
  const d = new Date(`${weekStart}T12:00:00Z`)
  d.setUTCDate(d.getUTCDate() + 7 * weeks)
  return d.toISOString().slice(0, 10)
}
