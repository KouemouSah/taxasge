'use client'

/**
 * MissionLinkSelect — links a new field inspection to today's mission (M2).
 *
 * Loads GET /inspections/missions/mine, pre-selects today's running (else
 * planned) mission, lets the agent pick another one when several are usable
 * today, or "no mission" (ad-hoc control). Renders nothing when the agent
 * has no mission today.
 */

import { useEffect, useState } from 'react'
import { useTranslations } from 'next-intl'
import { MapPinned } from 'lucide-react'
import { Label } from '@/components/ui/label'
import {
  Select, SelectContent, SelectItem, SelectTrigger, SelectValue,
} from '@/components/ui/select'
import { inspectionApi } from '@/modules/inspections/services/api'
import type { MyMission } from '@/modules/inspections/types'

const NONE = '__none__'

/** Today's running mission first, else the first planned one. */
export function defaultMissionId(items: MyMission[]): string | undefined {
  const usable = items.filter(m => m.usable_today)
  return (usable.find(m => m.status === 'in_progress') ?? usable[0])?.mission_id
}

interface Props {
  /** undefined = no mission linked */
  value: string | undefined
  onChange: (missionId: string | undefined) => void
}

export function MissionLinkSelect({ value, onChange }: Props) {
  const t = useTranslations('inspection')
  const [missions, setMissions] = useState<MyMission[]>([])

  useEffect(() => {
    let alive = true
    inspectionApi.myMissions()
      .then(res => {
        if (!alive) return
        setMissions(res.items)
        const def = defaultMissionId(res.items)
        if (def) onChange(def)
      })
      // No mission list → the inspection is simply created without a mission.
      .catch(() => { if (alive) setMissions([]) })
    return () => { alive = false }
    // eslint-disable-next-line react-hooks/exhaustive-deps -- load once
  }, [])

  const usable = missions.filter(m => m.usable_today)
  if (!usable.length) return null

  return (
    <div className="space-y-1.5">
      <Label className="flex items-center gap-1.5">
        <MapPinned className="h-4 w-4" aria-hidden="true" />
        {t('myMission.link')}
      </Label>
      <Select
        value={value ?? NONE}
        onValueChange={v => onChange(v === NONE ? undefined : v)}
      >
        <SelectTrigger aria-label={t('myMission.link')}>
          <SelectValue />
        </SelectTrigger>
        <SelectContent>
          {usable.map(m => (
            <SelectItem key={m.mission_id} value={m.mission_id}>
              {m.title} · {t('myMission.progress', { done: m.my_done, target: m.my_target })}
            </SelectItem>
          ))}
          <SelectItem value={NONE}>{t('myMission.none')}</SelectItem>
        </SelectContent>
      </Select>
      {value ? <p className="text-xs text-muted-foreground">{t('myMission.hint')}</p> : null}
    </div>
  )
}
