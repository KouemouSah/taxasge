'use client'

/**
 * Choice between paying the selection now (option 2: each payment fully
 * settles the chosen services) and an instalment plan (option 1: schedule
 * pro-rata over the chosen services, 2..N tranches before the deadline).
 *
 * The schedule shown is the backend preview (same split and due dates the
 * plan will get) — never recomputed client-side.
 */

import { CalendarClock, Wallet } from 'lucide-react'
import type { InstallmentOptions } from '../types'
import { formatDay, formatXAF, toLang } from '../utils/format'

export type PaymentSchedule = 'full' | 'installments'

interface InstallmentPlanPickerProps {
  options: InstallmentOptions
  schedule: PaymentSchedule
  installmentsCount: number | null
  /** Amount the plan would cover (selected obligations, remaining due). */
  amount: number
  /** The backend preview covers every payable obligation; a subset is re-split server-side. */
  coversAllPayable: boolean
  onScheduleChange: (schedule: PaymentSchedule) => void
  onCountChange: (count: number) => void
  locale: string
}

const labels = {
  title: { es: 'Modalidad de pago', fr: 'Modalité de paiement', en: 'Payment schedule' },
  full: { es: 'Pagar ahora', fr: 'Payer maintenant', en: 'Pay now' },
  fullDesc: {
    es: 'Un solo pago liquida los servicios seleccionados.',
    fr: 'Un seul paiement solde les services sélectionnés.',
    en: 'One payment settles the selected services.',
  },
  plan: { es: 'Pagar a plazos', fr: 'Payer en plusieurs fois', en: 'Pay in instalments' },
  planDesc: {
    es: 'Cuotas iguales repartidas entre los servicios, antes de la fecha límite.',
    fr: 'Échéances égales réparties sur les services, avant la date limite.',
    en: 'Equal tranches spread over the services, before the deadline.',
  },
  count: { es: 'Número de cuotas', fr: 'Nombre d\'échéances', en: 'Number of tranches' },
  deadline: { es: 'Fecha límite', fr: 'Date limite', en: 'Deadline' },
  schedule: { es: 'Calendario', fr: 'Échéancier', en: 'Schedule' },
  firstNow: {
    es: 'La primera cuota se paga ahora.',
    fr: 'La première échéance se paie maintenant.',
    en: 'The first tranche is paid now.',
  },
  approx: {
    es: 'Importes indicativos: el plan se recalcula sobre los servicios seleccionados.',
    fr: 'Montants indicatifs : le plan est recalculé sur les services sélectionnés.',
    en: 'Indicative amounts: the plan is recalculated on the selected services.',
  },
  frequency: {
    weekly: { es: 'semanal', fr: 'hebdomadaire', en: 'weekly' },
    biweekly: { es: 'quincenal', fr: 'bimensuelle', en: 'biweekly' },
    monthly: { es: 'mensual', fr: 'mensuelle', en: 'monthly' },
    quarterly: { es: 'trimestral', fr: 'trimestrielle', en: 'quarterly' },
  },
} as const

export function InstallmentPlanPicker({
  options, schedule, installmentsCount, amount, coversAllPayable,
  onScheduleChange, onCountChange, locale,
}: InstallmentPlanPickerProps) {
  const lang = toLang(locale)
  const preview = options.previews.find(p => p.installmentsCount === installmentsCount)
  const freq = labels.frequency[options.frequency]?.[lang] ?? options.frequency

  const choices: Array<{ id: PaymentSchedule; icon: typeof Wallet; title: string; desc: string }> = [
    { id: 'full', icon: Wallet, title: labels.full[lang], desc: labels.fullDesc[lang] },
    {
      id: 'installments', icon: CalendarClock, title: labels.plan[lang],
      desc: `${labels.planDesc[lang]} (${freq})`,
    },
  ]

  return (
    <div className="space-y-3">
      <h3 className="text-sm font-medium">{labels.title[lang]}</h3>
      <div role="radiogroup" aria-label={labels.title[lang]} className="grid gap-2 sm:grid-cols-2">
        {choices.map(c => {
          const Icon = c.icon
          const selected = schedule === c.id
          return (
            <button
              key={c.id}
              type="button"
              role="radio"
              aria-checked={selected}
              onClick={() => onScheduleChange(c.id)}
              className={`flex min-h-11 items-start gap-3 rounded-lg border p-3 text-left transition-colors ${
                selected ? 'border-primary bg-primary/5' : 'border-border hover:border-primary/30'
              }`}
            >
              <Icon className={`mt-0.5 h-5 w-5 shrink-0 ${selected ? 'text-primary' : 'text-muted-foreground'}`} />
              <span>
                <span className="block text-sm font-medium">{c.title}</span>
                <span className="block text-xs text-muted-foreground">{c.desc}</span>
              </span>
            </button>
          )
        })}
      </div>

      {schedule === 'installments' && (
        <div className="space-y-3 rounded-lg border p-3">
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-sm">{labels.count[lang]}</span>
            <div role="radiogroup" aria-label={labels.count[lang]} className="flex flex-wrap gap-1">
              {options.allowedCounts.map(n => (
                <button
                  key={n}
                  type="button"
                  role="radio"
                  aria-checked={installmentsCount === n}
                  onClick={() => onCountChange(n)}
                  className={`h-11 min-w-11 rounded-md border px-3 text-sm tabular-nums ${
                    installmentsCount === n
                      ? 'border-primary bg-primary text-primary-foreground'
                      : 'border-border hover:border-primary/40'
                  }`}
                >
                  {n}
                </button>
              ))}
            </div>
            {options.deadline && (
              <span className="ml-auto text-xs text-muted-foreground">
                {labels.deadline[lang]}: {formatDay(options.deadline, locale)}
              </span>
            )}
          </div>

          {preview && (
            <div>
              <p className="mb-1 text-xs font-medium text-muted-foreground">{labels.schedule[lang]}</p>
              <ol className="grid gap-1 sm:grid-cols-2">
                {(coversAllPayable
                  ? preview.installments
                  : splitEqual(amount, preview.installments.length).map((a, i) => ({
                      ...preview.installments[i], amount: a,
                    }))
                ).map(i => (
                  <li key={i.seq} className="flex justify-between rounded bg-muted px-2 py-1 text-xs">
                    <span>#{i.seq} · {formatDay(i.dueDate, locale)}</span>
                    <span className="tabular-nums font-medium">{formatXAF(i.amount)} XAF</span>
                  </li>
                ))}
              </ol>
              <p className="mt-2 text-xs text-muted-foreground">
                {labels.firstNow[lang]}{!coversAllPayable && ` ${labels.approx[lang]}`}
              </p>
            </div>
          )}
        </div>
      )}
    </div>
  )
}

/** Mirror of the backend split_equal (whole francs, remainder on the last tranche). */
export function splitEqual(total: number, count: number): number[] {
  if (count <= 0) return []
  const base = Math.floor(total / count)
  const out = Array.from({ length: count }, () => base)
  out[count - 1] = Math.round((total - base * (count - 1)) * 100) / 100
  return out
}
