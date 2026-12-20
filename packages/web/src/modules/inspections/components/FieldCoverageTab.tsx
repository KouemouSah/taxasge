'use client'

/**
 * FieldCoverageTab — yearly control coverage of the site (M7).
 *
 * Every licence must be controlled once per coverage window
 * (FIELD_COVERAGE_DAYS); the riskiest uncovered licences come first and
 * are the ones the weekly proposal picks.
 */

import { useCallback, useEffect, useState } from 'react'
import { useTranslations } from 'next-intl'
import { Badge } from '@/components/ui/badge'
import { Card, CardContent } from '@/components/ui/card'
import { Progress } from '@/components/ui/progress'
import { Skeleton } from '@/components/ui/skeleton'
import {
  Table, TableBody, TableCell, TableHead, TableHeader, TableRow,
} from '@/components/ui/table'
import { inspectionApi } from '@/modules/inspections/services/api'
import type { CoverageResponse } from '@/modules/inspections/types'
import { riskBadgeVariant } from '@/modules/inspections/utils/field-plan'
import { apiErrorDetail } from '@/modules/inspections/utils/api-error'

export function FieldCoverageTab({ locationFilter }: { locationFilter?: string }) {
  const t = useTranslations('fieldPlanning')
  const [data, setData] = useState<CoverageResponse | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')

  const load = useCallback(async () => {
    setLoading(true)
    setError('')
    try {
      setData(await inspectionApi.getCoverage(locationFilter))
    } catch (err) {
      setError(apiErrorDetail(err, t('error')))
    } finally {
      setLoading(false)
    }
  }, [locationFilter, t])

  useEffect(() => { load() }, [load])

  if (loading) return <Skeleton className="h-64 w-full" />
  if (error) return <p className="text-sm text-destructive" role="alert">{error}</p>
  if (!data || data.licences_total === 0) {
    return <p className="text-sm text-muted-foreground">{t('coverage.empty')}</p>
  }

  const kpis = [
    { key: 'rate', value: `${Math.round(data.coverage_rate * 100)}%` },
    { key: 'covered', value: `${data.licences_covered}/${data.licences_total}` },
    { key: 'never', value: String(data.licences_never_inspected) },
    { key: 'highRisk', value: String(data.high_risk) },
  ]

  return (
    <div className="flex h-full flex-col gap-3 overflow-hidden">
      <div className="grid flex-shrink-0 grid-cols-2 gap-2 md:grid-cols-4">
        {kpis.map((k) => (
          <Card key={k.key}>
            <CardContent className="p-3">
              <div className="text-xs text-muted-foreground">{t(`coverage.${k.key}`, { days: data.coverage_days })}</div>
              <div className="text-xl font-bold">{k.value}</div>
            </CardContent>
          </Card>
        ))}
      </div>
      <div className="grid min-h-0 flex-1 gap-3 md:grid-cols-[1fr_2fr]">
        <Card className="overflow-auto">
          <CardContent className="p-3">
            <h3 className="mb-2 text-sm font-semibold">{t('coverage.byCity')}</h3>
            <div className="flex flex-col gap-2">
              {data.by_city.map((c) => (
                <div key={c.city} className="text-xs">
                  <div className="flex justify-between">
                    <span>{c.city}</span>
                    <span className="text-muted-foreground">{c.covered}/{c.total}</span>
                  </div>
                  <Progress value={c.total ? (c.covered / c.total) * 100 : 0} className="h-1.5" />
                </div>
              ))}
            </div>
          </CardContent>
        </Card>
        <Card className="overflow-auto">
          <CardContent className="p-3">
            <h3 className="mb-2 text-sm font-semibold">{t('coverage.gaps')}</h3>
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>{t('coverage.company')}</TableHead>
                  <TableHead>{t('coverage.city')}</TableHead>
                  <TableHead>{t('coverage.lastControl')}</TableHead>
                  <TableHead>{t('coverage.risk')}</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {data.gaps.map((g) => (
                  <TableRow key={g.license_id}>
                    <TableCell className="text-xs font-medium">{g.company_name}</TableCell>
                    <TableCell className="text-xs">{[g.city_name, g.zone_code].filter(Boolean).join(' · ')}</TableCell>
                    <TableCell className="text-xs">{g.last_inspection_date ?? t('coverage.neverShort')}</TableCell>
                    <TableCell className="text-xs" title={g.risk_reasons.map((r) => t(`reason.${r.code}`)).join(' · ')}>
                      <Badge variant={riskBadgeVariant(g.risk_level)}>{Math.round(g.risk_score)}</Badge>
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </CardContent>
        </Card>
      </div>
    </div>
  )
}
