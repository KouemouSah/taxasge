'use client'

/**
 * MissionStatsTab — field control statistics of the site over a period (M6).
 *
 * Planned vs visited companies, results, off-site visits, photo evidence,
 * MED → payment, seals, field cash and yearly coverage; per agent (paginated)
 * and, for a national main-office supervisor, per site. The backend forces a
 * site-bound supervisor onto their own site.
 */

import { useCallback, useEffect, useState } from 'react'
import { useTranslations } from 'next-intl'
import { ChevronLeft, ChevronRight, Download } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Card, CardContent } from '@/components/ui/card'
import { Skeleton } from '@/components/ui/skeleton'
import {
  Select, SelectContent, SelectItem, SelectTrigger, SelectValue,
} from '@/components/ui/select'
import {
  Table, TableBody, TableCell, TableHead, TableHeader, TableRow,
} from '@/components/ui/table'
import { useToast } from '@/hooks/use-toast'
import { inspectionApi } from '@/modules/inspections/services/api'
import { saveBlob } from '@/modules/treasury/services/cashApi'
import type { FieldStatsResponse } from '@/modules/inspections/types'
import { apiErrorDetail } from '@/modules/inspections/utils/api-error'
import {
  STATS_PERIODS, type StatsPeriod, TONE_CLASS, pct, periodRange, statsCsvName, statsKpis,
} from '@/modules/inspections/utils/field-stats'

const PAGE_SIZE = 20

export function MissionStatsTab({ locationFilter }: { locationFilter?: string }) {
  const t = useTranslations('fieldStats')
  const { toast } = useToast()
  const [period, setPeriod] = useState<StatsPeriod>(30)
  const [page, setPage] = useState(1)
  const [data, setData] = useState<FieldStatsResponse | null>(null)
  const [loading, setLoading] = useState(true)
  const [exporting, setExporting] = useState(false)
  const [error, setError] = useState('')

  useEffect(() => { setPage(1) }, [period, locationFilter])

  const load = useCallback(async () => {
    setLoading(true)
    setError('')
    try {
      setData(await inspectionApi.getFieldStats({
        ...periodRange(period), entity_location_id: locationFilter, page, page_size: PAGE_SIZE,
      }))
    } catch (err) {
      setError(apiErrorDetail(err, t('error')))
    } finally {
      setLoading(false)
    }
  }, [period, locationFilter, page, t])

  useEffect(() => { load() }, [load])

  const exportCsv = async () => {
    setExporting(true)
    try {
      const range = periodRange(period)
      saveBlob(await inspectionApi.exportFieldStatsCsv({ ...range, entity_location_id: locationFilter }),
        statsCsvName(range))
    } catch (err) {
      toast({ variant: 'destructive', title: apiErrorDetail(err, t('error')) })
    } finally {
      setExporting(false)
    }
  }

  const pages = data ? Math.max(1, Math.ceil(data.agents_total / PAGE_SIZE)) : 1
  const cash = data?.field_cash

  return (
    <div className="flex h-full flex-col gap-3 overflow-hidden">
      <div className="flex flex-shrink-0 flex-wrap items-center gap-2">
        <Select value={String(period)} onValueChange={(v) => setPeriod(Number(v) as StatsPeriod)}>
          <SelectTrigger className="h-8 w-40" aria-label={t('period')}><SelectValue /></SelectTrigger>
          <SelectContent>
            {STATS_PERIODS.map((d) => (
              <SelectItem key={d} value={String(d)}>{t('lastDays', { days: d })}</SelectItem>
            ))}
          </SelectContent>
        </Select>
        {data && (
          <span className="text-xs text-muted-foreground">
            {t('missions', { total: data.missions.total, completed: data.missions.completed, open: data.missions.open })}
            {data.coverage && ` · ${t('coverage', { rate: pct(data.coverage.coverage_rate), days: data.coverage.coverage_days })}`}
            {cash?.avg_remittance_hours != null && ` · ${t('remittance', { hours: Math.round(cash.avg_remittance_hours) })}`}
          </span>
        )}
        <Button size="sm" variant="outline" className="ml-auto h-8 gap-1.5" onClick={exportCsv}
          disabled={exporting || !data || data.summary.inspections === 0}>
          <Download className="h-3.5 w-3.5" />{t('export')}
        </Button>
      </div>

      {loading && !data && <Skeleton className="h-64 w-full" />}
      {error && <p className="text-sm text-destructive" role="alert">{error}</p>}
      {!loading && !error && data && data.summary.inspections === 0 && data.targets.total === 0 && (
        <p className="text-sm text-muted-foreground">{t('empty')}</p>
      )}

      {data && (data.summary.inspections > 0 || data.targets.total > 0) && (
        <>
          <div className="grid flex-shrink-0 grid-cols-2 gap-2 sm:grid-cols-4 xl:grid-cols-7">
            {statsKpis(data).map((k) => (
              <Card key={k.key}>
                <CardContent className="p-2.5">
                  <div className="truncate text-xs text-muted-foreground">{t(`kpi.${k.key}`)}</div>
                  <div className={`text-lg font-bold ${TONE_CLASS[k.tone]}`}>{k.value}</div>
                  {k.detail && <div className="text-xs text-muted-foreground">{k.detail}</div>}
                </CardContent>
              </Card>
            ))}
          </div>

          <div className={`grid min-h-0 flex-1 gap-3 ${data.sites.length ? 'lg:grid-cols-[2fr_1fr]' : ''}`}>
            <Card className="flex min-h-0 flex-col overflow-hidden">
              <CardContent className="flex min-h-0 flex-1 flex-col p-3">
                <div className="mb-2 flex items-center justify-between">
                  <h3 className="text-sm font-semibold">{t('byAgent')}</h3>
                  {pages > 1 && (
                    <div className="flex items-center gap-1 text-xs">
                      <Button size="icon" variant="ghost" className="h-7 w-7" disabled={page <= 1}
                        onClick={() => setPage((p) => p - 1)} aria-label={t('prev')}>
                        <ChevronLeft className="h-4 w-4" />
                      </Button>
                      {page}/{pages}
                      <Button size="icon" variant="ghost" className="h-7 w-7" disabled={page >= pages}
                        onClick={() => setPage((p) => p + 1)} aria-label={t('next')}>
                        <ChevronRight className="h-4 w-4" />
                      </Button>
                    </div>
                  )}
                </div>
                <div className="min-h-0 flex-1 overflow-auto">
                  <Table>
                    <TableHeader>
                      <TableRow>
                        <TableHead>{t('col.agent')}</TableHead>
                        <TableHead className="text-right">{t('col.inspections')}</TableHead>
                        <TableHead className="text-right">{t('col.plan')}</TableHead>
                        <TableHead className="text-right">{t('col.nonConforme')}</TableHead>
                        <TableHead className="text-right">{t('col.offSite')}</TableHead>
                        <TableHead className="text-right">{t('col.evidence')}</TableHead>
                        <TableHead className="text-right">{t('col.collected')}</TableHead>
                      </TableRow>
                    </TableHeader>
                    <TableBody>
                      {data.agents.map((a) => (
                        <TableRow key={a.agent_id}>
                          <TableCell className="text-xs font-medium">{a.agent_name ?? '—'}</TableCell>
                          <TableCell className="text-right text-xs">{a.inspections}</TableCell>
                          <TableCell className="text-right text-xs">
                            {a.targets.due ? `${a.targets.visited}/${a.targets.due}` : '—'}
                          </TableCell>
                          <TableCell className="text-right text-xs">{a.non_conforme}</TableCell>
                          <TableCell className={`text-right text-xs ${a.off_site_unreviewed ? TONE_CLASS.bad : ''}`}>
                            {a.off_site}
                          </TableCell>
                          <TableCell className="text-right text-xs">{pct(a.kpis.evidence_coverage)}</TableCell>
                          <TableCell className="text-right text-xs">
                            {Math.round(a.collected_amount).toLocaleString('fr-FR')}
                          </TableCell>
                        </TableRow>
                      ))}
                    </TableBody>
                  </Table>
                </div>
              </CardContent>
            </Card>

            {data.sites.length > 0 && (
              <Card className="flex min-h-0 flex-col overflow-hidden">
                <CardContent className="min-h-0 flex-1 overflow-auto p-3">
                  <h3 className="mb-2 text-sm font-semibold">{t('bySite')}</h3>
                  <Table>
                    <TableHeader>
                      <TableRow>
                        <TableHead>{t('col.site')}</TableHead>
                        <TableHead className="text-right">{t('col.inspections')}</TableHead>
                        <TableHead className="text-right">{t('col.offSite')}</TableHead>
                        <TableHead className="text-right">{t('col.evidence')}</TableHead>
                      </TableRow>
                    </TableHeader>
                    <TableBody>
                      {data.sites.map((s) => (
                        <TableRow key={s.entity_location_id ?? 'none'}>
                          <TableCell className="text-xs font-medium">{s.site_name ?? '—'}</TableCell>
                          <TableCell className="text-right text-xs">{s.inspections}</TableCell>
                          <TableCell className="text-right text-xs">{s.off_site}</TableCell>
                          <TableCell className="text-right text-xs">{pct(s.kpis.evidence_coverage)}</TableCell>
                        </TableRow>
                      ))}
                    </TableBody>
                  </Table>
                </CardContent>
              </Card>
            )}
          </div>
        </>
      )}
    </div>
  )
}
