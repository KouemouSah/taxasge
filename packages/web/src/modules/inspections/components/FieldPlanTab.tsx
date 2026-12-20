'use client'

/**
 * FieldPlanTab — weekly control plan of a site (M7).
 *
 * The system PROPOSES (risk score, yearly coverage, neighbourhood, agents'
 * working days / absences / other missions); the supervisor reviews, moves,
 * removes or restores companies, then approves. Approval creates one
 * mission per day with ordered targets. Nothing is approved automatically.
 *
 * Layout: board agents × days (no page scroll, the board scrolls inside),
 * side column of unassigned / removed companies, a selection bar to move
 * several companies at once.
 */

import { useCallback, useEffect, useMemo, useState } from 'react'
import { useLocale, useTranslations } from 'next-intl'
import { toast } from 'sonner'
import {
  CalendarCheck, ChevronLeft, ChevronRight, RefreshCw, Sparkles, Trash2, Undo2, XCircle,
} from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import { Skeleton } from '@/components/ui/skeleton'
import {
  Select, SelectContent, SelectItem, SelectTrigger, SelectValue,
} from '@/components/ui/select'
import {
  AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent,
  AlertDialogDescription, AlertDialogFooter, AlertDialogHeader, AlertDialogTitle,
} from '@/components/ui/alert-dialog'
import { inspectionApi } from '@/modules/inspections/services/api'
import type { PlanDraft, PlanItem } from '@/modules/inspections/types'
import {
  agentDayBlock, buildBoard, canApprove, cellKey, mondayOf, riskBadgeVariant, shiftWeek,
} from '@/modules/inspections/utils/field-plan'
import { apiErrorDetail } from '@/modules/inspections/utils/api-error'

interface Props {
  locationFilter?: string
}

export function FieldPlanTab({ locationFilter }: Props) {
  const t = useTranslations('fieldPlanning')
  const locale = useLocale()
  const [week, setWeek] = useState(() => shiftWeek(mondayOf(new Date()), 1))
  const [draft, setDraft] = useState<PlanDraft | null>(null)
  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [selected, setSelected] = useState<Set<string>>(new Set())
  const [target, setTarget] = useState<{ agent?: string; day?: string }>({})
  const [confirmApprove, setConfirmApprove] = useState(false)

  const dayLabel = useCallback(
    (iso: string) => new Date(`${iso}T12:00:00Z`).toLocaleDateString(locale, {
      weekday: 'short', day: '2-digit', month: '2-digit', timeZone: 'UTC',
    }),
    [locale],
  )

  const load = useCallback(async () => {
    setLoading(true)
    setError('')
    try {
      setDraft(await inspectionApi.getPlanDraft(week, locationFilter))
      setSelected(new Set())
    } catch (err) {
      setError(apiErrorDetail(err, t('error')))
    } finally {
      setLoading(false)
    }
  }, [week, locationFilter, t])

  useEffect(() => { load() }, [load])

  const run = useCallback(async (fn: () => Promise<PlanDraft | null | void>, okMessage?: string) => {
    setBusy(true)
    try {
      const result = await fn()
      if (result) setDraft(result)
      if (okMessage) toast.success(okMessage)
    } catch (err) {
      toast.error(apiErrorDetail(err, t('error')))
    } finally {
      setBusy(false)
    }
  }, [t])

  const generate = (regenerate: boolean) => run(
    () => inspectionApi.generatePlanDraft({ week_start: week, entity_location_id: locationFilter, regenerate }),
    t('generated'),
  )

  const board = useMemo(() => (draft ? buildBoard(draft) : null), [draft])
  const editable = draft?.status === 'draft'

  const toggle = (id: string) => setSelected((prev) => {
    const next = new Set(prev)
    if (next.has(id)) next.delete(id)
    else next.add(id)
    return next
  })

  const moveSelected = () => {
    if (!draft || !selected.size || (!target.agent && !target.day)) return
    const ids = Array.from(selected)
    return run(async () => {
      let last: PlanDraft | null = null
      // Sequential: each move re-validates the agent's day server side.
      for (const id of ids) {
        last = await inspectionApi.updatePlanItem(draft.id, id, {
          agent_id: target.agent, planned_date: target.day,
        })
      }
      setSelected(new Set())
      return last
    }, t('moved', { count: ids.length }))
  }

  const setRemoved = (item: PlanItem, removed: boolean) => draft && run(
    () => inspectionApi.updatePlanItem(draft.id, item.id, { removed }),
  )

  const approve = () => draft && run(async () => {
    const res = await inspectionApi.approvePlanDraft(draft.id)
    toast.success(t('approved', { count: res.missions.length }))
    return inspectionApi.getPlanDraft(week, locationFilter)
  })

  const discard = () => draft && run(async () => {
    await inspectionApi.discardPlanDraft(draft.id)
    return null
  }).then(load)

  const renderItem = (item: PlanItem) => (
    <div
      key={item.id}
      className="flex items-start gap-1.5 rounded border bg-card p-1.5 text-xs"
      title={item.risk_reasons.map((r) => t(`reason.${r.code}`)).join(' · ')}
    >
      {editable && (
        <Checkbox
          checked={selected.has(item.id)}
          onCheckedChange={() => toggle(item.id)}
          aria-label={t('select', { name: item.company_name })}
          className="mt-0.5"
        />
      )}
      <div className="min-w-0 flex-1">
        <div className="truncate font-medium">{item.company_name}</div>
        <div className="truncate text-muted-foreground">
          {[item.zone_code, item.address].filter(Boolean).join(' · ') || item.city_name || '-'}
        </div>
        <div className="mt-0.5 flex flex-wrap gap-1">
          <Badge variant={riskBadgeVariant(item.risk_level)} className="px-1 py-0 text-[10px]">
            {Math.round(item.risk_score)}
          </Badge>
          {item.carried_over && (
            <Badge variant="outline" className="px-1 py-0 text-[10px]">{t('carried')}</Badge>
          )}
          {item.risk_reasons.slice(0, 1).map((r) => (
            <span key={r.code} className="text-muted-foreground">{t(`reason.${r.code}`)}</span>
          ))}
        </div>
      </div>
      {editable && (
        <Button
          variant="ghost" size="icon" className="h-6 w-6"
          onClick={() => setRemoved(item, !item.removed)}
          aria-label={item.removed ? t('restore') : t('remove')}
          disabled={busy}
        >
          {item.removed ? <Undo2 className="h-3.5 w-3.5" /> : <Trash2 className="h-3.5 w-3.5" />}
        </Button>
      )}
    </div>
  )

  return (
    <div className="flex h-full flex-col gap-2 overflow-hidden">
      {/* Toolbar */}
      <div className="flex flex-shrink-0 flex-wrap items-center gap-2">
        <Button variant="outline" size="icon" className="h-8 w-8" onClick={() => setWeek(shiftWeek(week, -1))} aria-label={t('prevWeek')}>
          <ChevronLeft className="h-4 w-4" />
        </Button>
        <span className="text-sm font-medium">{t('weekOf', { date: dayLabel(week) })}</span>
        <Button variant="outline" size="icon" className="h-8 w-8" onClick={() => setWeek(shiftWeek(week, 1))} aria-label={t('nextWeek')}>
          <ChevronRight className="h-4 w-4" />
        </Button>
        {draft && (
          <Badge variant={draft.status === 'approved' ? 'default' : 'secondary'}>{t(`status.${draft.status}`)}</Badge>
        )}
        {draft?.summary && (
          <span className="text-xs text-muted-foreground">
            {t('summary', {
              selected: draft.summary.selected ?? 0,
              candidates: draft.summary.candidates ?? 0,
              carried: draft.summary.carried ?? 0,
            })}
          </span>
        )}
        <div className="ml-auto flex items-center gap-2">
          {!draft && !loading && (
            <Button size="sm" onClick={() => generate(false)} disabled={busy}>
              <Sparkles className="mr-1 h-4 w-4" />{t('generate')}
            </Button>
          )}
          {editable && (
            <>
              <Button size="sm" variant="outline" onClick={() => generate(true)} disabled={busy}>
                <RefreshCw className="mr-1 h-4 w-4" />{t('regenerate')}
              </Button>
              <Button size="sm" variant="ghost" onClick={discard} disabled={busy}>
                <XCircle className="mr-1 h-4 w-4" />{t('discard')}
              </Button>
              <Button size="sm" onClick={() => setConfirmApprove(true)} disabled={busy || !draft || !canApprove(draft)}>
                <CalendarCheck className="mr-1 h-4 w-4" />{t('approve')}
              </Button>
            </>
          )}
        </div>
      </div>

      {/* Selection bar */}
      {editable && selected.size > 0 && draft && (
        <div className="flex flex-shrink-0 flex-wrap items-center gap-2 rounded border bg-muted p-2 text-sm">
          <span>{t('selectedCount', { count: selected.size })}</span>
          <Select value={target.agent ?? ''} onValueChange={(v) => setTarget((p) => ({ ...p, agent: v }))}>
            <SelectTrigger className="h-8 w-48" aria-label={t('moveToAgent')}><SelectValue placeholder={t('moveToAgent')} /></SelectTrigger>
            <SelectContent>
              {draft.agents.map((a) => <SelectItem key={a.agent_id} value={a.agent_id}>{a.agent_name}</SelectItem>)}
            </SelectContent>
          </Select>
          <Select value={target.day ?? ''} onValueChange={(v) => setTarget((p) => ({ ...p, day: v }))}>
            <SelectTrigger className="h-8 w-40" aria-label={t('moveToDay')}><SelectValue placeholder={t('moveToDay')} /></SelectTrigger>
            <SelectContent>
              {(board?.days ?? []).map((d) => <SelectItem key={d} value={d}>{dayLabel(d)}</SelectItem>)}
            </SelectContent>
          </Select>
          <Button size="sm" onClick={moveSelected} disabled={busy || (!target.agent && !target.day)}>{t('move')}</Button>
          <Button size="sm" variant="ghost" onClick={() => setSelected(new Set())}>{t('clearSelection')}</Button>
        </div>
      )}

      {/* Body */}
      {loading ? (
        <Skeleton className="h-full w-full" />
      ) : error ? (
        <p className="text-sm text-destructive" role="alert">{error}</p>
      ) : !draft || !board ? (
        <div className="flex flex-1 flex-col items-center justify-center gap-2 text-sm text-muted-foreground">
          <p>{t('empty')}</p>
          <p className="max-w-md text-center text-xs">{t('emptyHint')}</p>
        </div>
      ) : (
        <div className="flex min-h-0 flex-1 gap-2">
          <div className="min-w-0 flex-1 overflow-auto rounded border">
            <table className="w-full table-fixed border-collapse text-xs">
              <thead className="sticky top-0 z-10 bg-muted">
                <tr>
                  <th className="w-32 p-1.5 text-left">{t('agent')}</th>
                  {board.days.map((d) => <th key={d} className="p-1.5 text-left">{dayLabel(d)}</th>)}
                </tr>
              </thead>
              <tbody>
                {draft.agents.length === 0 && (
                  <tr><td colSpan={board.days.length + 1} className="p-3 text-muted-foreground">{t('noAgents')}</td></tr>
                )}
                {draft.agents.map((a) => (
                  <tr key={a.agent_id} className="border-t align-top">
                    <td className="p-1.5 font-medium">{a.agent_name}</td>
                    {board.days.map((d) => {
                      const block = agentDayBlock(a, d)
                      const items = board.cells[cellKey(a.agent_id, d)] ?? []
                      return (
                        <td key={d} className={`p-1 ${block ? 'bg-muted/60' : ''}`}>
                          {block && !items.length ? (
                            <span className="text-muted-foreground">{t(`block.${block}`)}</span>
                          ) : (
                            <div className="flex flex-col gap-1">
                              <span className="text-muted-foreground">{t('count', { count: items.length })}</span>
                              {items.map(renderItem)}
                            </div>
                          )}
                        </td>
                      )
                    })}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <aside className="flex w-64 flex-shrink-0 flex-col gap-2 overflow-auto">
            <section>
              <h3 className="mb-1 text-xs font-semibold">{t('unassigned', { count: board.unassigned.length })}</h3>
              <div className="flex flex-col gap-1">
                {board.unassigned.length ? board.unassigned.map(renderItem) : (
                  <p className="text-xs text-muted-foreground">{t('noneUnassigned')}</p>
                )}
              </div>
            </section>
            {board.removed.length > 0 && (
              <section>
                <h3 className="mb-1 text-xs font-semibold">{t('removed', { count: board.removed.length })}</h3>
                <div className="flex flex-col gap-1 opacity-70">{board.removed.map(renderItem)}</div>
              </section>
            )}
          </aside>
        </div>
      )}

      <AlertDialog open={confirmApprove} onOpenChange={setConfirmApprove}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t('approveTitle')}</AlertDialogTitle>
            <AlertDialogDescription>
              {t('approveConfirm', {
                count: draft?.items.filter((i) => !i.removed).length ?? 0,
                days: new Set(draft?.items.filter((i) => !i.removed).map((i) => i.planned_date)).size,
              })}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{t('cancel')}</AlertDialogCancel>
            <AlertDialogAction onClick={() => { setConfirmApprove(false); approve() }}>{t('approve')}</AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  )
}
