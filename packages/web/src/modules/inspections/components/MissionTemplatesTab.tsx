'use client'

/**
 * MissionTemplatesTab — CRUD for recurring mission templates.
 * Create, toggle, run manually, delete templates.
 */

import { useCallback, useEffect, useState } from 'react'
import { useTranslations } from 'next-intl'
import { toast } from 'sonner'
import {
  Plus, Play, Trash2, RefreshCw, Clock,
} from 'lucide-react'
import { Card, CardContent } from '@/components/ui/card'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Switch } from '@/components/ui/switch'
import { Skeleton } from '@/components/ui/skeleton'
import { Textarea } from '@/components/ui/textarea'
import {
  Select, SelectContent, SelectItem, SelectTrigger, SelectValue,
} from '@/components/ui/select'
import {
  Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle,
} from '@/components/ui/dialog'
import { inspectionApi } from '@/modules/inspections/services/api'
import type { MissionTemplate, MissionTemplateOptions } from '@/modules/inspections/types'

interface Props {
  locationFilter?: string
}

// i18n keys of the day indexes served by the backend (0 = Monday).
const DAY_KEYS = ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun']

export function MissionTemplatesTab({ locationFilter: _locationFilter }: Props) {
  const t = useTranslations('inspection')
  const [templates, setTemplates] = useState<MissionTemplate[]>([])
  const [loading, setLoading] = useState(true)
  const [showCreate, setShowCreate] = useState(false)
  const [runningId, setRunningId] = useState<string | null>(null)

  // Create form
  const [formName, setFormName] = useState('')
  const [formRecurrence, setFormRecurrence] = useState('weekly')
  const [formDayOfWeek, setFormDayOfWeek] = useState(0)
  const [formDayOfMonth, setFormDayOfMonth] = useState(1)
  // Biweekly: first week of the cycle (default: this week, server side)
  const [formAnchor, setFormAnchor] = useState('')
  const [formTarget, setFormTarget] = useState(10)
  const [formNotes, setFormNotes] = useState('')
  const [creating, setCreating] = useState(false)
  // Form referential (recurrences, days, bounds) served by the backend.
  const [options, setOptions] = useState<MissionTemplateOptions | null>(null)

  useEffect(() => {
    inspectionApi.templateOptions().then(setOptions).catch(() => {
      toast.error(t('common.error', { defaultMessage: 'Error' }))
    })
  }, [t])
  const needsDow = !!options?.needs_day_of_week.includes(formRecurrence)
  const needsDom = !!options?.needs_day_of_month.includes(formRecurrence)
  const needsAnchor = !!options?.needs_anchor_date.includes(formRecurrence)

  const fetchTemplates = useCallback(async () => {
    try {
      setLoading(true)
      const data = await inspectionApi.listTemplates()
      setTemplates(data)
    } catch {
      toast.error(t('common.error', { defaultMessage: 'Error' }))
    } finally {
      setLoading(false)
    }
  }, [t])

  useEffect(() => { fetchTemplates() }, [fetchTemplates])

  const handleCreate = useCallback(async () => {
    if (!formName.trim()) return
    setCreating(true)
    try {
      await inspectionApi.createTemplate({
        name: formName.trim(),
        recurrence: formRecurrence,
        day_of_week: needsDow ? formDayOfWeek : undefined,
        day_of_month: needsDom ? formDayOfMonth : undefined,
        anchor_date: needsAnchor && formAnchor ? formAnchor : undefined,
        target_inspections_per_agent: formTarget,
        notes: formNotes.trim() || undefined,
      })
      toast.success(t('missions.templateCreated', { defaultMessage: 'Template created' }))
      setShowCreate(false)
      setFormName('')
      setFormNotes('')
      fetchTemplates()
    } catch (err) {
      toast.error(String(err))
    } finally {
      setCreating(false)
    }
  }, [formName, formRecurrence, formDayOfWeek, formDayOfMonth, formAnchor, formTarget, formNotes, needsDow, needsDom, needsAnchor, t, fetchTemplates])

  const handleToggle = useCallback(async (tpl: MissionTemplate) => {
    try {
      await inspectionApi.updateTemplate(tpl.id, { is_active: !tpl.is_active })
      fetchTemplates()
    } catch (err) {
      toast.error(String(err))
    }
  }, [fetchTemplates])

  const handleRun = useCallback(async (tpl: MissionTemplate) => {
    setRunningId(tpl.id)
    try {
      const result = await inspectionApi.runTemplate(tpl.id)
      toast.success(
        `${t('missions.missionCreated', { defaultMessage: 'Mission created' })}: ${result.mission_date} (${result.agents_assigned} agents)`
      )
      fetchTemplates()
    } catch (err) {
      toast.error(String(err))
    } finally {
      setRunningId(null)
    }
  }, [t, fetchTemplates])

  const handleDelete = useCallback(async (id: string) => {
    try {
      await inspectionApi.deleteTemplate(id)
      toast.success(t('missions.templateDeleted', { defaultMessage: 'Template deleted' }))
      fetchTemplates()
    } catch (err) {
      toast.error(String(err))
    }
  }, [t, fetchTemplates])

  if (loading) {
    return <div className="space-y-3">{[1,2].map(i => <Skeleton key={i} className="h-24 rounded-lg" />)}</div>
  }

  return (
    <div className="space-y-4">
      {/* Header */}
      <div className="flex justify-between items-center">
        <p className="text-sm text-muted-foreground">
          {t('missions.templatesDesc', { defaultMessage: 'Recurring templates auto-create missions on schedule.' })}
        </p>
        <Button size="sm" onClick={() => setShowCreate(true)} className="gap-1.5">
          <Plus className="h-3.5 w-3.5" />
          {t('missions.newTemplate', { defaultMessage: 'New template' })}
        </Button>
      </div>

      {/* Template list */}
      {templates.length === 0 ? (
        <Card>
          <CardContent className="py-12 text-center text-muted-foreground">
            <Clock className="h-10 w-10 mx-auto mb-2 opacity-40" />
            <p>{t('missions.noTemplates', { defaultMessage: 'No templates configured' })}</p>
          </CardContent>
        </Card>
      ) : (
        templates.map((tpl) => (
          <Card key={tpl.id} className={!tpl.is_active ? 'opacity-60' : ''}>
            <CardContent className="p-4">
              <div className="flex items-start justify-between">
                <div className="flex-1">
                  <div className="flex items-center gap-2 mb-1">
                    <span className="font-medium">{tpl.name}</span>
                    <Badge variant="secondary">
                      {t(`missions.${tpl.recurrence}`, { defaultMessage: tpl.recurrence })}
                    </Badge>
                    {tpl.day_of_week != null && (
                      <span className="text-xs text-muted-foreground">
                        {t(`missions.days.${DAY_KEYS[tpl.day_of_week]}`, { defaultMessage: DAY_KEYS[tpl.day_of_week] })}
                      </span>
                    )}
                    {tpl.day_of_month != null && (
                      <span className="text-xs text-muted-foreground">
                        {t('missions.dayLabel', { defaultMessage: 'Day' })} {tpl.day_of_month}
                      </span>
                    )}
                  </div>
                  <div className="flex gap-4 text-xs text-muted-foreground">
                    <span>{tpl.target_inspections_per_agent} {t('missions.inspPerAgent', { defaultMessage: 'insp/agent' })}</span>
                    {tpl.default_agent_ids && (
                      <span>{tpl.default_agent_ids.length} {t('missions.defaultAgentsLabel', { defaultMessage: 'agents' })}</span>
                    )}
                    {tpl.zone_ids && (
                      <span>{tpl.zone_ids.length} {t('missions.zonesLabel', { defaultMessage: 'zones' })}</span>
                    )}
                  </div>
                  {tpl.last_created_at && (
                    <p className="text-xs text-muted-foreground mt-1">
                      {t('missions.lastRun', { defaultMessage: 'Last run' })}: {new Date(tpl.last_created_at).toLocaleDateString()}
                    </p>
                  )}
                </div>
                <div className="flex items-center gap-2">
                  <Switch
                    checked={tpl.is_active}
                    onCheckedChange={() => handleToggle(tpl)}
                    title={tpl.is_active ? 'Active' : 'Inactive'}
                  />
                  <Button
                    size="sm" variant="outline" className="gap-1"
                    onClick={() => handleRun(tpl)}
                    disabled={!tpl.is_active || runningId === tpl.id}
                  >
                    {runningId === tpl.id ? <RefreshCw className="h-3 w-3 animate-spin" /> : <Play className="h-3 w-3" />}
                    {t('missions.runNow', { defaultMessage: 'Run' })}
                  </Button>
                  <Button
                    size="icon" variant="ghost" className="h-8 w-8"
                    onClick={() => handleDelete(tpl.id)}
                  >
                    <Trash2 className="h-3.5 w-3.5 text-destructive" />
                  </Button>
                </div>
              </div>
            </CardContent>
          </Card>
        ))
      )}

      {/* Create dialog */}
      <Dialog open={showCreate} onOpenChange={setShowCreate}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t('missions.newTemplate', { defaultMessage: 'New template' })}</DialogTitle>
          </DialogHeader>
          <div className="space-y-4">
            <div>
              <Label>{t('common.name', { defaultMessage: 'Name' })}</Label>
              <Input value={formName} onChange={e => setFormName(e.target.value)} placeholder={t('missions.templateNamePlaceholder')} />
            </div>
            <div>
              <Label>{t('missions.recurrence', { defaultMessage: 'Recurrence' })}</Label>
              <Select value={formRecurrence} onValueChange={setFormRecurrence}>
                <SelectTrigger><SelectValue /></SelectTrigger>
                <SelectContent>
                  {(options?.recurrences ?? []).map(rec => (
                    <SelectItem key={rec} value={rec}>{t(`missions.${rec}`, { defaultMessage: rec })}</SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
            {needsDow && (
              <div>
                <Label>{t('missions.dayOfWeek', { defaultMessage: 'Day of week' })}</Label>
                <Select value={String(formDayOfWeek)} onValueChange={v => setFormDayOfWeek(Number(v))}>
                  <SelectTrigger><SelectValue /></SelectTrigger>
                  <SelectContent>
                    {(options?.days_of_week ?? []).map(i => (
                      <SelectItem key={i} value={String(i)}>{t(`missions.days.${DAY_KEYS[i]}`, { defaultMessage: DAY_KEYS[i] })}</SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
            )}
            {needsAnchor && (
              <div>
                <Label htmlFor="tpl-anchor">{t('missions.anchorDate', { defaultMessage: 'First week of the cycle' })}</Label>
                <Input id="tpl-anchor" type="date" value={formAnchor} onChange={e => setFormAnchor(e.target.value)} />
              </div>
            )}
            {needsDom && (
              <div>
                <Label>{t('missions.dayOfMonth', { defaultMessage: 'Day of month' })}</Label>
                <Input type="number" min={options?.day_of_month.min ?? 1} max={options?.day_of_month.max ?? 28} value={formDayOfMonth} onChange={e => setFormDayOfMonth(Number(e.target.value))} />
              </div>
            )}
            <div>
              <Label>{t('missions.targetPerAgent', { defaultMessage: 'Target per agent' })}</Label>
              <Input type="number" min={1} max={100} value={formTarget} onChange={e => setFormTarget(Number(e.target.value))} />
            </div>
            <div>
              <Label>{t('inspection.notes', { defaultMessage: 'Notes' })}</Label>
              <Textarea value={formNotes} onChange={e => setFormNotes(e.target.value)} rows={2} />
            </div>
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setShowCreate(false)}>{t('common.cancel', { defaultMessage: 'Cancel' })}</Button>
            <Button onClick={handleCreate} disabled={creating || !formName.trim()}>
              {creating ? <RefreshCw className="h-3.5 w-3.5 animate-spin mr-1" /> : <Plus className="h-3.5 w-3.5 mr-1" />}
              {t('common.create', { defaultMessage: 'Create' })}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  )
}
