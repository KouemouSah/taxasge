'use client'

/**
 * OMS Agent Escalations — Read-only view of obligations the agent has escalated.
 *
 * Source: GET /agent/service-requests/my-escalations?direction=sent (the
 * escalations this agent sent to a supervisor). No action buttons — the
 * supervisor handles resolution.
 *
 * @route /[locale]/dashboard/agent/oms/escalations
 */

import { useRouter } from 'next/navigation'
import { useQuery } from '@tanstack/react-query'
import { useTranslations } from 'next-intl'
import { useLocale } from 'next-intl'
import {
  ArrowLeft, AlertTriangle, Clock, CheckCircle2, RefreshCw,
  Building2, Calendar,
} from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent } from '@/components/ui/card'
import {
  Table, TableBody, TableCell, TableHead, TableHeader, TableRow,
} from '@/components/ui/table'
import {
  agentRequestsApi,
  type EscalationListItem,
} from '@/modules/agent-dashboard/services/agent-requests-api'

const PAGE_SIZE = 50

function fmtDate(d: string | null | undefined, locale: string): string {
  if (!d) return 'N/A'
  try { return new Date(d).toLocaleDateString(locale, { day: '2-digit', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit' }) }
  catch { return d }
}

const STATUS_COLORS: Record<EscalationListItem['escalationStatus'], string> = {
  pending: 'bg-amber-100 text-amber-800',
  in_review: 'bg-blue-100 text-blue-800',
  resolved: 'bg-green-100 text-green-800',
}

export default function OmsEscalationsPage() {
  const t = useTranslations('oms')
  const locale = useLocale()
  const router = useRouter()

  const { data, isLoading, isError, refetch } = useQuery({
    queryKey: ['oms-my-escalations'],
    queryFn: () => agentRequestsApi.getMyEscalations({ direction: 'sent', pageSize: PAGE_SIZE }),
    staleTime: 30_000,
  })

  const escalations = data?.items ?? []
  const pendingCount = escalations.filter(e => e.escalationStatus === 'pending').length

  return (
    <div className="space-y-4 p-4">
      <div className="flex items-center gap-3">
        <Button variant="ghost" size="icon" onClick={() => router.push(`/${locale}/dashboard/agent/oms`)}>
          <ArrowLeft className="h-4 w-4" />
        </Button>
        <div className="flex-1">
          <h1 className="text-xl font-bold flex items-center gap-2">
            <AlertTriangle className="h-5 w-5 text-amber-500" />
            {t('escalations.myTitle')}
          </h1>
          <p className="text-sm text-muted-foreground">{t('escalations.mySubtitle')}</p>
        </div>
        <div className="flex items-center gap-2">
          {pendingCount > 0 && (
            <Badge variant="destructive" className="text-xs">{t('escalations.pendingCount', { count: pendingCount })}</Badge>
          )}
          <Button variant="outline" size="sm" onClick={() => refetch()} disabled={isLoading} aria-label={t('escalations.refresh')}>
            <RefreshCw className={`h-3.5 w-3.5 ${isLoading ? 'animate-spin' : ''}`} />
          </Button>
        </div>
      </div>

      <Card>
        <CardContent className="p-0">
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead className="text-xs">{t('escalations.reference')}</TableHead>
                <TableHead className="text-xs">{t('escalations.reason')}</TableHead>
                <TableHead className="text-xs">{t('escalations.date')}</TableHead>
                <TableHead className="text-xs">{t('escalations.status')}</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {isLoading ? (
                <TableRow><TableCell colSpan={4} className="text-center py-8">{t('escalations.loading')}</TableCell></TableRow>
              ) : isError ? (
                <TableRow>
                  <TableCell colSpan={4} className="text-center py-8 text-destructive">{t('escalations.loadError')}</TableCell>
                </TableRow>
              ) : escalations.length === 0 ? (
                <TableRow>
                  <TableCell colSpan={4} className="text-center py-12 text-muted-foreground">
                    <CheckCircle2 className="h-8 w-8 mx-auto mb-2 opacity-30" />
                    <p>{t('escalations.noEscalations')}</p>
                  </TableCell>
                </TableRow>
              ) : escalations.map(esc => (
                <TableRow key={esc.id}>
                  <TableCell className="text-xs">
                    <div className="flex items-center gap-1.5">
                      <Building2 className="h-3.5 w-3.5 text-muted-foreground" />
                      <span className="font-mono font-medium">{esc.caseReference}</span>
                    </div>
                    <span className="text-[10px] text-muted-foreground">{esc.caseType}</span>
                  </TableCell>
                  <TableCell className="text-xs max-w-[320px] truncate" title={esc.reason}>{esc.reason || 'N/A'}</TableCell>
                  <TableCell className="text-xs">
                    <span className="flex items-center gap-1">
                      <Calendar className="h-3 w-3" />
                      {fmtDate(esc.escalatedAt, locale)}
                    </span>
                  </TableCell>
                  <TableCell>
                    <Badge className={`text-[10px] ${STATUS_COLORS[esc.escalationStatus] ?? 'bg-gray-100'}`}>
                      {esc.escalationStatus === 'pending' && <Clock className="h-3 w-3 mr-1" />}
                      {esc.escalationStatus === 'in_review' && <AlertTriangle className="h-3 w-3 mr-1" />}
                      {esc.escalationStatus === 'resolved' && <CheckCircle2 className="h-3 w-3 mr-1" />}
                      {t(`escalations.statusLabel.${esc.escalationStatus}`)}
                    </Badge>
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
          {data && data.total > escalations.length && (
            <p className="px-4 py-2 text-xs text-muted-foreground border-t">
              {t('escalations.showingOf', { shown: escalations.length, total: data.total })}
            </p>
          )}
        </CardContent>
      </Card>
    </div>
  )
}
