'use client'

import { Loader2, CreditCard, Info } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Separator } from '@/components/ui/separator'
import { CompanyInfoCard } from './CompanyInfoCard'
import { BundleErrorAlert } from './BundleErrorAlert'
import { InstallmentPlanCard } from './InstallmentPlanCard'
import { InstallmentPlanPicker } from './InstallmentPlanPicker'
import { PaymentMethodSelector } from './PaymentMethodSelector'
import type { UseBundleWizardReturn } from '../hooks/useBundleWizard'
import type { BundlePaymentResult } from '../types'
import { walletWaitUrl } from '@/modules/payments/utils/payment-flow'
import { formatXAF, toLang } from '../utils/format'

interface BundlePaymentStepProps {
  wizard: UseBundleWizardReturn
  locale: string
}

const labels = {
  title: { es: 'Pago de Obligaciones', fr: 'Paiement des Obligations', en: 'Obligations Payment' },
  summary: { es: 'Resumen', fr: 'Résumé', en: 'Summary' },
  obligations: { es: 'obligaciones seleccionadas', fr: 'obligations sélectionnées', en: 'selected obligations' },
  totalToPay: { es: 'Total a pagar', fr: 'Total à payer', en: 'Total to pay' },
  collector: {
    es: 'Un único pago al Tesoro (ventanilla única), repartido después entre las entidades.',
    fr: 'Un paiement unique au Trésor (guichet unique), réparti ensuite entre les entités.',
    en: 'One payment to the Treasury (single counter), then allocated to each entity.',
  },
  pay: { es: 'Pagar', fr: 'Payer', en: 'Pay' },
  payTranche: { es: 'Pagar la cuota', fr: 'Payer l\'échéance', en: 'Pay tranche' },
  processing: { es: 'Procesando pago...', fr: 'Traitement du paiement...', en: 'Processing payment...' },
  optionsUnavailable: {
    es: 'El pago a plazos no está disponible en este momento. Puede pagar ahora.',
    fr: 'Le paiement échelonné est momentanément indisponible. Vous pouvez payer maintenant.',
    en: 'Instalments are unavailable right now. You can pay now.',
  },
  mode: {
    per_line: { es: 'Por línea', fr: 'Par ligne', en: 'Per line' },
    consolidated: { es: 'Consolidado', fr: 'Consolidé', en: 'Consolidated' },
  },
} as const

export function BundlePaymentStep({ wizard, locale }: BundlePaymentStepProps) {
  const lang = toLang(locale)

  // Mobile wallet flows have no checkout page: hand over to the waiting
  // screen; "Try again" returns to the company page.
  const payThen = (run: () => Promise<BundlePaymentResult | null>) => async () => {
    const result = await run()
    if (!result) return
    const companyId = wizard.selectedCompany?.id
    const url = walletWaitUrl({
      locale,
      requestId: result.serviceRequestId,
      initiation: result,
      backPath: companyId ? `/${locale}/dashboard/empresas/${companyId}` : null,
    })
    if (url) window.location.assign(url)
  }

  if (!wizard.licenseData) return null

  if (wizard.isPaymentProcessing) {
    return (
      <div className="flex flex-col items-center justify-center py-16 text-center" role="status">
        <Loader2 className="mb-4 h-8 w-8 animate-spin text-primary" />
        <p className="text-sm text-muted-foreground">{labels.processing[lang]}</p>
      </div>
    )
  }

  const plan = wizard.activePlan
  const nextTranche = plan?.installments.find(i => i.seq === plan.nextInstallmentSeq) ?? null
  const selectedObligations = wizard.licenseData.obligations.filter(
    o => wizard.selectedObligationIds.has(o.id),
  )
  const installments = wizard.paymentOptions?.installments
  const payableCount = wizard.paymentOptions?.payableObligations.length ?? 0
  const showPicker = !plan && !!installments?.eligible
  const firstTranche = wizard.paymentSchedule === 'installments' && wizard.installmentsCount
    ? Math.floor(wizard.selectedRemaining / wizard.installmentsCount)
    : null
  // Amount charged by this click: next tranche, first tranche (indicative), or the selection.
  const amountNow = nextTranche?.amount ?? firstTranche ?? wizard.selectedRemaining

  return (
    <div className="space-y-5">
      {wizard.selectedCompany && (
        <CompanyInfoCard company={wizard.selectedCompany} locale={locale} compact />
      )}

      <h2 className="text-lg font-semibold">{labels.title[lang]}</h2>

      {plan ? (
        <InstallmentPlanCard plan={plan} locale={locale} compact />
      ) : (
        <div className="space-y-3 rounded-lg border p-4">
          <div className="flex items-center justify-between text-sm">
            <h3 className="font-medium">{labels.summary[lang]}</h3>
            <span className="text-muted-foreground">
              {labels.mode[wizard.selectedMode][lang]} · {selectedObligations.length} {labels.obligations[lang]}
            </span>
          </div>
          <Separator />
          <ul className="max-h-40 space-y-1 overflow-y-auto">
            {selectedObligations.map(obl => {
              const remaining = wizard.paymentOptions?.payableObligations.find(p => p.id === obl.id)?.remaining
              return (
                <li key={obl.id} className="flex justify-between text-sm">
                  <span className="mr-4 truncate">{obl.fiscalServiceName}</span>
                  <span className="shrink-0 tabular-nums">{formatXAF(remaining ?? obl.total)} XAF</span>
                </li>
              )
            })}
          </ul>
          <Separator />
          <div className="flex justify-between font-semibold">
            <span>{labels.totalToPay[lang]}</span>
            <span className="tabular-nums">{formatXAF(wizard.selectedRemaining)} XAF</span>
          </div>
          <p className="flex items-start gap-1.5 text-xs text-muted-foreground">
            <Info className="mt-0.5 h-3.5 w-3.5 shrink-0" />
            {labels.collector[lang]}
          </p>
        </div>
      )}

      {showPicker && installments && (
        <InstallmentPlanPicker
          options={installments}
          schedule={wizard.paymentSchedule}
          installmentsCount={wizard.installmentsCount}
          amount={wizard.selectedRemaining}
          coversAllPayable={selectedObligations.length === payableCount}
          onScheduleChange={wizard.setPaymentSchedule}
          onCountChange={wizard.setInstallmentsCount}
          locale={locale}
        />
      )}
      {!plan && wizard.paymentOptionsUnavailable && (
        <p className="text-xs text-muted-foreground">{labels.optionsUnavailable[lang]}</p>
      )}

      <PaymentMethodSelector
        method={wizard.paymentMethod}
        phone={wizard.phoneNumber}
        methods={wizard.paymentOptions?.paymentMethods}
        providerCode={wizard.providerCode}
        onMethodChange={wizard.setPaymentMethod}
        onPhoneChange={wizard.setPhoneNumber}
        onProviderChange={wizard.setProviderCode}
        locale={locale}
        idPrefix="bundle-pay"
      />

      <BundleErrorAlert
        error={wizard.apiError}
        locale={locale}
        onRetry={payThen(wizard.retryPayment)}
        onBack={wizard.goBack}
        onClear={wizard.clearError}
      />

      <Button
        className="h-12 w-full text-base"
        disabled={!wizard.canGoNext || wizard.isPaymentProcessing}
        onClick={payThen(wizard.submitPayment)}
      >
        <CreditCard className="mr-2 h-5 w-5" />
        {plan || firstTranche !== null ? labels.payTranche[lang] : labels.pay[lang]}{' '}
        {formatXAF(amountNow)} XAF
      </Button>
    </div>
  )
}
