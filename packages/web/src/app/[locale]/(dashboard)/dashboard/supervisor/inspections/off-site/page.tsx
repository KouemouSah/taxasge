'use client'

/**
 * Off-site inspections (M3) — supervisor review queue.
 *
 * An inspection whose GPS fix is farther than FIELD_OFFSITE_DISTANCE_M from
 * the company's recorded position is flagged, never blocked. The supervisor
 * justifies each flag (or resets a wrong company position) from the
 * inspection detail; this page lists open and reviewed flags in scope.
 */

import { useCallback, useEffect, useState } from 'react'
import { useRouter } from 'next/navigation'
import { useLocale, useTranslations } from 'next-intl'
import { ArrowLeft, MapPinOff, RefreshCw } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Card, CardContent } from '@/components/ui/card'
import { Skeleton } from '@/components/ui/skeleton'
import { Tabs, TabsList, TabsTrigger } from '@/components/ui/tabs'
import { extractApiError } from '@/core/api/errors'
import { inspectionApi } from '@/modules/inspections/services/api'
import type { OffSiteInspection } from '@/modules/inspections/types'

export default function OffSiteInspectionsPage() {
  const router = useRouter()
  const locale = useLocale() as 'es' | 'fr' | 'en'
  const t = useTranslations('inspection.evidence')
  const tc = useTranslations('inspection.common')
  const [reviewed, setReviewed] = useState(false)
  const [items, setItems] = useState<OffSiteInspection[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')

  const load = useCallback(async () => {
    setLoading(true)
    setError('')
    try {
      setItems(await inspectionApi.listOffSite(reviewed))
    } catch (err) {
      setError(extractApiError(err, locale).message)
    } finally {
      setLoading(false)
    }
  }, [reviewed, locale])

  useEffect(() => { load() }, [load])

  const fmt = (d: string | null) => (d ? new Date(d).toLocaleString(locale) : '—')

  return (
    <div className="space-y-3 p-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <Button variant="ghost" size="sm" className="min-h-[44px]"
            onClick={() => router.push(`/${locale}/dashboard/supervisor/inspections`)}>
            <ArrowLeft className="h-4 w-4" aria-hidden="true" />
            <span className="sr-only">{tc('back')}</span>
          </Button>
          <h1 className="flex items-center gap-2 text-lg font-semibold">
            <MapPinOff className="h-5 w-5 text-destructive" aria-hidden="true" /> {t('queueTitle')}
          </h1>
        </div>
        <div className="flex items-center gap-2">
          <Tabs value={reviewed ? 'reviewed' : 'open'} onValueChange={v => setReviewed(v === 'reviewed')}>
            <TabsList>
              <TabsTrigger value="open">{t('queueOpen')}</TabsTrigger>
              <TabsTrigger value="reviewed">{t('queueReviewed')}</TabsTrigger>
            </TabsList>
          </Tabs>
          <Button variant="outline" size="sm" className="min-h-[44px]" onClick={load} disabled={loading}>
            <RefreshCw className="h-4 w-4" aria-hidden="true" />
            <span className="sr-only">{tc('refresh')}</span>
          </Button>
        </div>
      </div>
      <p className="text-xs text-muted-foreground">{t('queueHint')}</p>

      {error ? <p role="alert" className="text-sm text-destructive">{error}</p> : null}

      {loading ? (
        <div className="space-y-2">{[0, 1, 2].map(i => <Skeleton key={i} className="h-14 w-full" />)}</div>
      ) : items.length === 0 ? (
        <Card><CardContent className="p-6 text-center text-sm text-muted-foreground">{t('queueEmpty')}</CardContent></Card>
      ) : (
        <ul className="grid gap-2 md:grid-cols-2 xl:grid-cols-3">
          {items.map(it => (
            <li key={it.id}>
              <button
                type="button"
                onClick={() => router.push(`/${locale}/dashboard/supervisor/inspections/${it.id}`)}
                className="w-full rounded-lg border p-3 text-left text-sm transition-colors hover:bg-muted/50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring min-h-[44px]"
              >
                <div className="flex items-center justify-between gap-2">
                  <span className="truncate font-medium">{it.company_name ?? '—'}</span>
                  <span className="shrink-0 font-mono text-xs text-destructive">
                    {t('meters', { distance: Math.round(Number(it.distance_m ?? 0)) })}
                  </span>
                </div>
                <p className="text-xs text-muted-foreground">
                  {it.agent_name ?? '—'} · {it.site_name ?? '—'} · {fmt(it.gps_received_at)}
                </p>
                {it.off_site_review_note ? (
                  <p className="mt-1 line-clamp-2 text-xs">{it.off_site_review_note}</p>
                ) : null}
              </button>
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}
