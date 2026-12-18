'use client'

import { useState } from 'react'
import { CheckCircle2, Home, FileText, Download, Loader2 } from 'lucide-react'
import Link from 'next/link'
import { Button } from '@/components/ui/button'
import { Separator } from '@/components/ui/separator'
import { Badge } from '@/components/ui/badge'
import { paymentsApi } from '@/modules/payments/services/api'
import type { UseBundleWizardReturn } from '../hooks/useBundleWizard'
import { formatXAF, toLang } from '../utils/format'

interface BundleConfirmationStepProps {
  wizard: UseBundleWizardReturn
  locale: string
}

const labels = {
  success: { es: 'Pago registrado', fr: 'Paiement enregistré', en: 'Payment registered' },
  reference: { es: 'Referencia de pago', fr: 'Référence de paiement', en: 'Payment reference' },
  amount: { es: 'Monto', fr: 'Montant', en: 'Amount' },
  tranche: { es: 'Cuota', fr: 'Échéance', en: 'Tranche' },
  obligations: { es: 'Obligaciones', fr: 'Obligations', en: 'Obligations' },
  collector: { es: 'Cobrado por', fr: 'Encaissé par', en: 'Collected by' },
  allocation: { es: 'Reparto por entidad', fr: 'Répartition par entité', en: 'Allocation per entity' },
  slip: { es: 'Descargar el comprobante (QR)', fr: 'Télécharger le justificatif (QR)', en: 'Download the slip (QR)' },
  slipError: {
    es: 'No se pudo descargar el comprobante. Reintente.',
    fr: 'Impossible de télécharger le justificatif. Réessayez.',
    en: 'Could not download the slip. Retry.',
  },
  nextSteps: { es: 'Próximos pasos', fr: 'Prochaines étapes', en: 'Next steps' },
  cashStep1: {
    es: 'Presente el comprobante con QR en la ventanilla del Tesoro y pague el importe exacto.',
    fr: 'Présentez le justificatif avec QR au guichet du Trésor et payez le montant exact.',
    en: 'Present the QR slip at the Treasury counter and pay the exact amount.',
  },
  onlineStep1: {
    es: 'Su pago se confirma automáticamente al recibir la respuesta del operador.',
    fr: 'Votre paiement est confirmé automatiquement à la réponse de l\'opérateur.',
    en: 'Your payment is confirmed automatically once the operator answers.',
  },
  step2: {
    es: 'Recibirá un recibo único; el importe se reparte después entre las entidades.',
    fr: 'Vous recevrez un reçu unique ; le montant est ensuite réparti entre les entités.',
    en: 'You will receive a single receipt; the amount is then allocated to each entity.',
  },
  step3: {
    es: 'Pagado todo, recibirá una atestación de pago; la licencia se emite cuando cada ministerio haya tramitado su parte.',
    fr: 'Une fois tout payé, vous recevrez une attestation de paiement ; la licence est délivrée quand chaque ministère a traité sa part.',
    en: 'Once everything is paid you get a payment attestation; the licence is issued when each ministry has processed its part.',
  },
  trancheStep: {
    es: 'Pague las cuotas siguientes desde la ficha de su empresa antes de cada vencimiento.',
    fr: 'Payez les échéances suivantes depuis la fiche de votre entreprise avant chaque date.',
    en: 'Pay the next tranches from your company page before each due date.',
  },
  viewCompany: { es: 'Ver mi empresa', fr: 'Voir mon entreprise', en: 'View my company' },
  viewRequests: { es: 'Ver mis solicitudes', fr: 'Voir mes demandes', en: 'View my requests' },
  backToDashboard: { es: 'Volver al inicio', fr: 'Retour au tableau de bord', en: 'Back to Dashboard' },
} as const

export function BundleConfirmationStep({ wizard, locale }: BundleConfirmationStepProps) {
  const lang = toLang(locale)
  const result = wizard.paymentResult
  const [slipBusy, setSlipBusy] = useState(false)
  const [slipFailed, setSlipFailed] = useState(false)

  if (!result) return null

  const message = lang === 'fr' ? result.messageFr : lang === 'en' ? result.messageEn : result.messageEs
  const manual = !!result.slipUrl
  const isTranche = !!result.installmentSeq
  const plan = wizard.activePlan
  const companyId = wizard.selectedCompany?.id

  const downloadSlip = async () => {
    setSlipBusy(true)
    setSlipFailed(false)
    try {
      await paymentsApi.downloadPaymentSlip(result.paymentId, result.paymentReference)
    } catch {
      setSlipFailed(true)
    } finally {
      setSlipBusy(false)
    }
  }

  return (
    <div className="mx-auto max-w-2xl space-y-4">
      <div className="flex items-center gap-3">
        <div className="flex h-12 w-12 shrink-0 items-center justify-center rounded-full bg-success-subtle">
          <CheckCircle2 className="h-6 w-6 text-success" />
        </div>
        <div>
          <h2 className="text-xl font-semibold">{labels.success[lang]}</h2>
          {message && <p className="text-sm text-muted-foreground">{message}</p>}
        </div>
      </div>

      <div className="grid gap-4 md:grid-cols-2">
        <div className="space-y-2 rounded-lg border p-4 text-sm">
          <div className="flex items-center justify-between gap-2">
            <span className="text-muted-foreground">{labels.reference[lang]}</span>
            <Badge variant="outline" className="font-mono">{result.paymentReference}</Badge>
          </div>
          <div className="flex justify-between">
            <span className="text-muted-foreground">{labels.amount[lang]}</span>
            <span className="font-semibold tabular-nums">{formatXAF(result.totalAmount)} XAF</span>
          </div>
          {isTranche ? (
            <div className="flex justify-between">
              <span className="text-muted-foreground">{labels.tranche[lang]}</span>
              <span className="tabular-nums">
                {result.installmentSeq}{plan ? `/${plan.installmentsCount}` : ''}
              </span>
            </div>
          ) : (
            <div className="flex justify-between">
              <span className="text-muted-foreground">{labels.obligations[lang]}</span>
              <span>{result.obligationsCount}</span>
            </div>
          )}
          {result.collectorEntityCode && (
            <div className="flex justify-between">
              <span className="text-muted-foreground">{labels.collector[lang]}</span>
              <span className="font-medium">{result.collectorEntityCode}</span>
            </div>
          )}
          {!!result.beneficiaries?.length && (
            <>
              <Separator />
              <p className="text-xs font-medium text-muted-foreground">{labels.allocation[lang]}</p>
              <ul className="space-y-1">
                {result.beneficiaries.map(b => (
                  <li key={b.entityCode} className="flex justify-between text-xs">
                    <span>{b.entityCode} <span className="text-muted-foreground">({b.count})</span></span>
                    <span className="tabular-nums">{formatXAF(b.subtotal)} XAF</span>
                  </li>
                ))}
              </ul>
            </>
          )}
          {manual && (
            <>
              <Button className="mt-2 w-full" onClick={downloadSlip} disabled={slipBusy}>
                {slipBusy
                  ? <Loader2 className="mr-2 h-4 w-4 animate-spin" />
                  : <Download className="mr-2 h-4 w-4" />}
                {labels.slip[lang]}
              </Button>
              {slipFailed && (
                <p role="alert" className="text-xs text-destructive">{labels.slipError[lang]}</p>
              )}
            </>
          )}
        </div>

        <div className="space-y-2 rounded-lg border p-4">
          <h3 className="text-sm font-medium">{labels.nextSteps[lang]}</h3>
          <ol className="list-inside list-decimal space-y-1.5 text-sm text-muted-foreground">
            <li>{manual ? labels.cashStep1[lang] : labels.onlineStep1[lang]}</li>
            <li>{labels.step2[lang]}</li>
            {isTranche && <li>{labels.trancheStep[lang]}</li>}
            <li>{labels.step3[lang]}</li>
          </ol>
        </div>
      </div>

      <div className="flex flex-col justify-center gap-3 sm:flex-row">
        {companyId && (
          <Button variant="outline" asChild>
            <Link href={`/${locale}/dashboard/empresas/${companyId}`}>
              <FileText className="mr-2 h-4 w-4" />
              {labels.viewCompany[lang]}
            </Link>
          </Button>
        )}
        <Button variant="outline" asChild>
          <Link href={`/${locale}/dashboard/service-requests`}>
            <FileText className="mr-2 h-4 w-4" />
            {labels.viewRequests[lang]}
          </Link>
        </Button>
        <Button asChild>
          <Link href={`/${locale}/dashboard`}>
            <Home className="mr-2 h-4 w-4" />
            {labels.backToDashboard[lang]}
          </Link>
        </Button>
      </div>
    </div>
  )
}
