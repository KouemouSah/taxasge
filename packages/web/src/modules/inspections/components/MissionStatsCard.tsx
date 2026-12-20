'use client'

/**
 * MissionStatsCard — plan, evidence and cash figures of one mission (M6),
 * plus the report PDF (QR-verifiable) once the mission is completed.
 */

import { useEffect, useState } from 'react'
import { useTranslations } from 'next-intl'
import { FileDown } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Card, CardContent } from '@/components/ui/card'
import { Skeleton } from '@/components/ui/skeleton'
import { useToast } from '@/hooks/use-toast'
import { inspectionApi } from '@/modules/inspections/services/api'
import { saveBlob } from '@/modules/treasury/services/cashApi'
import type { MissionFieldStatsResponse } from '@/modules/inspections/types'
import { apiErrorDetail } from '@/modules/inspections/utils/api-error'
import { TONE_CLASS, statsKpis } from '@/modules/inspections/utils/field-stats'

export function MissionStatsCard({ missionId, status, missionDate }: {
  missionId: string
  status: string
  missionDate: string
}) {
  const t = useTranslations('fieldStats')
  const { toast } = useToast()
  const [data, setData] = useState<MissionFieldStatsResponse | null>(null)
  const [error, setError] = useState('')
  const [downloading, setDownloading] = useState(false)

  useEffect(() => {
    let alive = true
    setError('')
    inspectionApi.getMissionStats(missionId)
      .then((d) => { if (alive) setData(d) })
      .catch((err) => { if (alive) setError(apiErrorDetail(err, t('error'))) })
    return () => { alive = false }
  }, [missionId, status, t])

  const download = async () => {
    setDownloading(true)
    try {
      saveBlob(await inspectionApi.downloadMissionReport(missionId),
        `mission_report_${missionDate}_${missionId.slice(0, 8)}.pdf`)
    } catch (err) {
      toast({ variant: 'destructive', title: apiErrorDetail(err, t('error')) })
    } finally {
      setDownloading(false)
    }
  }

  return (
    <Card>
      <CardContent className="p-3">
        <div className="mb-2 flex items-center justify-between">
          <span className="text-sm font-medium">{t('missionTitle')}</span>
          {status === 'completed' && (
            <Button size="sm" variant="outline" className="h-7 gap-1 text-xs" onClick={download} disabled={downloading}>
              <FileDown className="h-3 w-3" /> {t('report')}
            </Button>
          )}
        </div>
        {error && <p className="text-xs text-destructive" role="alert">{error}</p>}
        {!data && !error && <Skeleton className="h-14 w-full" />}
        {data && (
          <div className="grid grid-cols-2 gap-2 sm:grid-cols-4 xl:grid-cols-7">
            {statsKpis(data).map((k) => (
              <div key={k.key} className="rounded-md border p-2">
                <div className="truncate text-[11px] text-muted-foreground">{t(`kpi.${k.key}`)}</div>
                <div className={`text-sm font-bold ${TONE_CLASS[k.tone]}`}>{k.value}</div>
                {k.detail && <div className="text-[11px] text-muted-foreground">{k.detail}</div>}
              </div>
            ))}
          </div>
        )}
      </CardContent>
    </Card>
  )
}
