'use client'

/**
 * Instalment plan summary: progress (amount paid / total), next tranche,
 * full schedule with per-tranche status. Actions (pay / cancel) are passed
 * in by the host screen (wizard payment step, company page).
 */

import type { ReactNode } from 'react'
import { CalendarClock } from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Progress } from '@/components/ui/progress'
import type { InstallmentPlan, InstallmentStatus, InstallmentPlanStatus } from '../types'
import { formatDay, formatXAF, toLang } from '../utils/format'

interface InstallmentPlanCardProps {
  plan: InstallmentPlan
  locale: string
  /** Pay / cancel controls rendered under the schedule. */
  footer?: ReactNode
  /** Compact = schedule collapsed to the next tranche (wizard). */
  compact?: boolean
}

export const INSTALLMENT_STATUS_LABELS: Record<InstallmentStatus, { es: string; fr: string; en: string }> = {
  pending: { es: 'Pendiente', fr: 'À payer', en: 'Due' },
  payment_pending: { es: 'Pago en curso', fr: 'Paiement en cours', en: 'Payment in progress' },
  paid: { es: 'Pagada', fr: 'Payée', en: 'Paid' },
  overdue: { es: 'Vencida', fr: 'En retard', en: 'Overdue' },
  cancelled: { es: 'Anulada', fr: 'Annulée', en: 'Cancelled' },
}

export const PLAN_STATUS_LABELS: Record<InstallmentPlanStatus, { es: string; fr: string; en: string }> = {
  active: { es: 'En curso', fr: 'En cours', en: 'Active' },
  completed: { es: 'Completado', fr: 'Soldé', en: 'Completed' },
  defaulted: { es: 'Incumplido', fr: 'Défaillant', en: 'Defaulted' },
  cancelled: { es: 'Anulado', fr: 'Annulé', en: 'Cancelled' },
}

const STATUS_VARIANT: Record<InstallmentStatus, 'default' | 'secondary' | 'destructive' | 'outline'> = {
  pending: 'outline',
  payment_pending: 'secondary',
  paid: 'default',
  overdue: 'destructive',
  cancelled: 'secondary',
}

const labels = {
  title: { es: 'Plan de pago a plazos', fr: 'Plan de paiement échelonné', en: 'Instalment plan' },
  paid: { es: 'Pagado', fr: 'Payé', en: 'Paid' },
  remaining: { es: 'Restante', fr: 'Restant', en: 'Remaining' },
  next: { es: 'Próxima cuota', fr: 'Prochaine échéance', en: 'Next tranche' },
  overdueWarn: {
    es: 'Cuota vencida: regularice para evitar el incumplimiento del plan y las penalizaciones.',
    fr: 'Échéance en retard : régularisez pour éviter la défaillance du plan et les pénalités.',
    en: 'Overdue tranche: pay now to avoid the plan defaulting and penalties.',
  },
} as const

export function InstallmentPlanCard({ plan, locale, footer, compact = false }: InstallmentPlanCardProps) {
  const lang = toLang(locale)
  const pct = plan.totalAmount > 0 ? Math.min(100, Math.round((plan.amountPaid / plan.totalAmount) * 100)) : 0
  const next = plan.installments.find(i => i.seq === plan.nextInstallmentSeq) ?? null
  const hasOverdue = plan.installments.some(i => i.status === 'overdue')
  const shown = compact && next ? [next] : plan.installments

  return (
    <section className="space-y-3 rounded-lg border p-4" aria-label={labels.title[lang]}>
      <div className="flex items-center justify-between gap-2">
        <h3 className="flex items-center gap-2 text-sm font-semibold">
          <CalendarClock className="h-4 w-4 text-primary" />
          {labels.title[lang]}
        </h3>
        <Badge variant={plan.status === 'defaulted' ? 'destructive' : 'outline'}>
          {PLAN_STATUS_LABELS[plan.status]?.[lang] ?? plan.status}
        </Badge>
      </div>

      <div className="space-y-1">
        <Progress value={pct} aria-label={`${pct}%`} />
        <div className="flex justify-between text-xs text-muted-foreground">
          <span>{labels.paid[lang]}: <span className="tabular-nums">{formatXAF(plan.amountPaid)}</span> / {formatXAF(plan.totalAmount)} XAF</span>
          <span>{labels.remaining[lang]}: <span className="tabular-nums">{formatXAF(plan.remaining)}</span> XAF</span>
        </div>
      </div>

      {hasOverdue && (
        <p role="alert" className="rounded bg-destructive/10 px-2 py-1 text-xs text-destructive">
          {labels.overdueWarn[lang]}
        </p>
      )}

      {compact && next && (
        <p className="text-xs font-medium text-muted-foreground">{labels.next[lang]}</p>
      )}
      <ol className="space-y-1">
        {shown.map(i => (
          <li
            key={i.seq}
            className={`flex items-center justify-between gap-2 rounded px-2 py-1 text-sm ${
              i.payable ? 'bg-primary/5 font-medium' : ''
            }`}
          >
            <span className="tabular-nums">
              {i.seq}/{plan.installmentsCount} · {formatDay(i.dueDate, locale)}
            </span>
            <span className="flex items-center gap-2">
              <span className="tabular-nums">{formatXAF(i.amount)} XAF</span>
              <Badge variant={STATUS_VARIANT[i.status]} className="text-xs">
                {INSTALLMENT_STATUS_LABELS[i.status]?.[lang] ?? i.status}
              </Badge>
            </span>
          </li>
        ))}
      </ol>

      {footer}
    </section>
  )
}
