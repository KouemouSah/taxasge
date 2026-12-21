'use client'

/**
 * Company page — instalment plan of the current licence.
 *
 * - Active plan: schedule + progress, pay the next tranche (mobile money →
 *   gateway redirect; cash → slip with QR), cancel before the first payment.
 * - No plan but instalments allowed: discreet entry point to the wizard.
 *
 * Self-contained (own queries); invalidates the company detail / payments
 * queries after each action so the KPIs stay in sync.
 */

import { useState } from 'react'
import Link from 'next/link'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { CalendarClock, CreditCard, Download, Loader2, XCircle } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { extractApiError, type StructuredApiError } from '@/core/api/errors'
import { paymentsApi } from '@/modules/payments/services/api'
import { bundleWorkflowApi } from '../services/bundle-workflow-api'
import type { BundlePaymentResult } from '../types'
import { formatXAF, toLang } from '../utils/format'
import { walletWaitUrl } from '@/modules/payments/utils/payment-flow'
import { BundleErrorAlert } from './BundleErrorAlert'
import { InstallmentPlanCard } from './InstallmentPlanCard'
import { PaymentMethodSelector, canSubmitMethod, paymentExtras } from './PaymentMethodSelector'

interface LicencePlanPanelProps {
  licenseId: string
  companyId: string
  locale: string
}

const labels = {
  payTranche: { es: 'Pagar la cuota', fr: 'Payer l\'échéance', en: 'Pay tranche' },
  cancel: { es: 'Anular el plan', fr: 'Annuler le plan', en: 'Cancel the plan' },
  confirmCancel: {
    es: '¿Anular el plan? Las obligaciones vuelven a ser pagables en una sola vez.',
    fr: 'Annuler le plan ? Les obligations redeviennent payables en une fois.',
    en: 'Cancel the plan? The obligations become payable at once again.',
  },
  confirm: { es: 'Confirmar', fr: 'Confirmer', en: 'Confirm' },
  keep: { es: 'Mantener', fr: 'Conserver', en: 'Keep' },
  registered: { es: 'Pago de la cuota registrado', fr: 'Paiement de l\'échéance enregistré', en: 'Tranche payment registered' },
  reference: { es: 'Referencia', fr: 'Référence', en: 'Reference' },
  slip: { es: 'Comprobante (QR)', fr: 'Justificatif (QR)', en: 'Slip (QR)' },
  slipError: {
    es: 'No se pudo descargar el comprobante.',
    fr: 'Impossible de télécharger le justificatif.',
    en: 'Could not download the slip.',
  },
  inProgress: {
    es: 'Una cuota está en curso de pago: el resultado aparecerá aquí.',
    fr: 'Une échéance est en cours de paiement : le résultat apparaîtra ici.',
    en: 'A tranche is being paid: the result will show here.',
  },
  eligible: {
    es: 'Puede pagar esta licencia a plazos (hasta {n} cuotas).',
    fr: 'Vous pouvez payer cette licence en plusieurs fois (jusqu\'à {n} échéances).',
    en: 'You can pay this licence in instalments (up to {n} tranches).',
  },
  choose: { es: 'Elegir', fr: 'Choisir', en: 'Choose' },
  loading: { es: 'Cargando las opciones de pago…', fr: 'Chargement des options de paiement…', en: 'Loading payment options…' },
  loadError: {
    es: 'Opciones de pago no disponibles.',
    fr: 'Options de paiement indisponibles.',
    en: 'Payment options unavailable.',
  },
  retry: { es: 'Reintentar', fr: 'Réessayer', en: 'Retry' },
} as const

export function LicencePlanPanel({ licenseId, companyId, locale }: LicencePlanPanelProps) {
  const lang = toLang(locale)
  const qc = useQueryClient()
  const [method, setMethod] = useState<string | null>(null)
  const [phone, setPhone] = useState('')
  const [providerCode, setProviderCode] = useState<string | null>(null)
  const [confirmCancel, setConfirmCancel] = useState(false)
  const [error, setError] = useState<StructuredApiError | null>(null)
  const [lastResult, setLastResult] = useState<BundlePaymentResult | null>(null)
  const [slipFailed, setSlipFailed] = useState(false)

  const optionsKey = ['licence-payment-options', licenseId]
  const { data: options, isLoading, isError, refetch } = useQuery({
    queryKey: optionsKey,
    queryFn: () => bundleWorkflowApi.getPaymentOptions(licenseId),
    staleTime: 30_000,
  })

  const refreshAll = () => {
    void qc.invalidateQueries({ queryKey: optionsKey })
    void qc.invalidateQueries({ queryKey: ['company-detail', companyId] })
    void qc.invalidateQueries({ queryKey: ['company-payments', companyId] })
  }

  const plan = options?.activePlan ?? null
  const next = plan?.installments.find(i => i.seq === plan.nextInstallmentSeq) ?? null
  const trancheInFlight = !!plan?.installments.some(i => i.status === 'payment_pending')
  const cancellable = !!plan && plan.amountPaid <= 0
    && !plan.installments.some(i => i.status === 'paid' || i.status === 'payment_pending')

  const pay = useMutation({
    mutationFn: () => {
      if (!plan || !next || !method) throw new Error('INSTALLMENT_NOT_PAYABLE')
      return bundleWorkflowApi.payInstallment(licenseId, plan.id, next.seq, {
        paymentMethod: method,
        ...paymentExtras(method, phone, options?.paymentMethods, providerCode),
      })
    },
    onMutate: () => { setError(null); setLastResult(null); setSlipFailed(false) },
    onSuccess: result => {
      if (result.redirectUrl) {
        window.location.href = result.redirectUrl
        return
      }
      // Mobile wallet: waiting screen ("Try again" returns to this company)
      const waitUrl = walletWaitUrl({
        locale,
        requestId: result.serviceRequestId,
        initiation: result,
        backPath: `/${locale}/dashboard/empresas/${companyId}`,
      })
      if (waitUrl) {
        window.location.assign(waitUrl)
        return
      }
      setLastResult(result)
      refreshAll()
    },
    onError: e => setError(extractApiError(e, lang)),
  })

  const cancel = useMutation({
    mutationFn: () => {
      if (!plan) throw new Error('PLAN_NOT_FOUND')
      return bundleWorkflowApi.cancelPaymentPlan(licenseId, plan.id)
    },
    onMutate: () => setError(null),
    onSuccess: () => { setConfirmCancel(false); refreshAll() },
    onError: e => { setConfirmCancel(false); setError(extractApiError(e, lang)) },
  })

  const downloadSlip = async (r: BundlePaymentResult) => {
    setSlipFailed(false)
    try {
      await paymentsApi.downloadPaymentSlip(r.paymentId, r.paymentReference)
    } catch {
      setSlipFailed(true)
    }
  }

  if (isLoading) {
    return (
      <p role="status" className="flex items-center gap-2 text-xs text-muted-foreground">
        <Loader2 className="h-3.5 w-3.5 animate-spin" /> {labels.loading[lang]}
      </p>
    )
  }
  if (isError || !options) {
    return (
      <div role="alert" className="flex items-center gap-2 rounded-lg border p-2 text-xs text-muted-foreground">
        <span>{labels.loadError[lang]}</span>
        <Button size="sm" variant="ghost" className="h-9" onClick={() => void refetch()}>
          {labels.retry[lang]}
        </Button>
      </div>
    )
  }

  if (!plan) {
    // Empty state: no plan and none possible → nothing to add to the page.
    const isEmpty = !options.installments.eligible
    if (isEmpty) return null
    return (
      <div className="flex flex-wrap items-center gap-2 rounded-lg border p-3 text-sm">
        <CalendarClock className="h-4 w-4 text-primary" />
        <span>{labels.eligible[lang].replace('{n}', String(options.installments.maxInstallments))}</span>
        <Button asChild size="sm" variant="outline" className="ml-auto h-9">
          <Link href={`/${locale}/dashboard/bundle-payment?companyId=${companyId}`}>{labels.choose[lang]}</Link>
        </Button>
      </div>
    )
  }

  const footer = (
    <div className="space-y-3 border-t pt-3">
      {lastResult && (
        <div role="status" className="space-y-2 rounded bg-success-subtle p-2 text-sm text-success-subtle-foreground">
          <p className="font-medium">{labels.registered[lang]}</p>
          <p>{labels.reference[lang]}: <span className="font-mono">{lastResult.paymentReference}</span></p>
          {lastResult.slipUrl && (
            <Button size="sm" variant="outline" className="h-9" onClick={() => downloadSlip(lastResult)}>
              <Download className="mr-1 h-4 w-4" /> {labels.slip[lang]}
            </Button>
          )}
          {slipFailed && <p role="alert" className="text-xs text-destructive">{labels.slipError[lang]}</p>}
        </div>
      )}

      {trancheInFlight && !lastResult && (
        <p className="text-xs text-muted-foreground">{labels.inProgress[lang]}</p>
      )}

      {next && !trancheInFlight && (
        <>
          <PaymentMethodSelector
            method={method}
            phone={phone}
            methods={options?.paymentMethods}
            providerCode={providerCode}
            onMethodChange={(m) => { setMethod(m); setProviderCode(null) }}
            onPhoneChange={setPhone}
            onProviderChange={setProviderCode}
            locale={locale}
            idPrefix={`plan-${plan.id}`}
          />
          <Button
            className="h-11 w-full"
            disabled={!canSubmitMethod(method, phone, options?.paymentMethods, providerCode) || pay.isPending}
            onClick={() => pay.mutate()}
          >
            {pay.isPending
              ? <Loader2 className="mr-2 h-4 w-4 animate-spin" />
              : <CreditCard className="mr-2 h-4 w-4" />}
            {labels.payTranche[lang]} {next.seq}/{plan.installmentsCount} · {formatXAF(next.amount)} XAF
          </Button>
        </>
      )}

      <BundleErrorAlert
        error={error}
        locale={locale}
        onRetry={() => pay.mutate()}
        onBack={() => { setError(null); refreshAll() }}
        onClear={() => setError(null)}
      />

      {cancellable && (confirmCancel ? (
        <div className="flex flex-wrap items-center gap-2 text-sm">
          <span className="text-muted-foreground">{labels.confirmCancel[lang]}</span>
          <Button size="sm" variant="destructive" className="h-9" disabled={cancel.isPending} onClick={() => cancel.mutate()}>
            {cancel.isPending && <Loader2 className="mr-1 h-4 w-4 animate-spin" />}
            {labels.confirm[lang]}
          </Button>
          <Button size="sm" variant="ghost" className="h-9" onClick={() => setConfirmCancel(false)}>
            {labels.keep[lang]}
          </Button>
        </div>
      ) : (
        <Button size="sm" variant="ghost" className="h-9 text-muted-foreground" onClick={() => setConfirmCancel(true)}>
          <XCircle className="mr-1 h-4 w-4" /> {labels.cancel[lang]}
        </Button>
      ))}
    </div>
  )

  return <InstallmentPlanCard plan={plan} locale={locale} footer={footer} />
}
