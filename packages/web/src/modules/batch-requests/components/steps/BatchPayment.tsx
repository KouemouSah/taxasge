'use client'

import { useState, useEffect, useMemo } from 'react'
import { useLocale, useTranslations } from 'next-intl'
import {
  CreditCard,
  Banknote,
  Smartphone,
  Loader2,
  AlertCircle,
  CheckCircle,
  Users,
  UserX,
  ArrowRight,
  RefreshCw,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Label } from '@/components/ui/label'
import { Badge } from '@/components/ui/badge'
import { Alert, AlertDescription } from '@/components/ui/alert'
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from '@/components/ui/card'
import { toast } from 'sonner'
import type { UseBatchSessionReturn } from '../../hooks/useBatchSession'
import { WalletProviderFields } from '@/modules/payments/components/WalletProviderFields'
import { citizenMethodLabel, isRoutingErrorCode } from '@/modules/payments/types/routing'
import {
  canSubmitElectronic,
  phoneToSend,
  providerCodeToSend,
  storeMaskedPhone,
} from '@/modules/payments/utils/payment-flow'

/** Methods with labels under batch.payment.method_* / methodDesc_* */
const LABELLED_METHODS = ['mobile_money', 'card', 'bank_transfer', 'cash'] as const

const PAYMENT_METHOD_ICONS: Record<string, typeof CreditCard> = {
  mobile_money: Smartphone,
  card: CreditCard,
  bank_transfer: Banknote,
  cash: Banknote,
}

interface BatchPaymentProps {
  hook: UseBatchSessionReturn
  onSuccess: (batchId: string, redirectUrl?: string) => void
}

export function BatchPayment({ hook, onSuccess }: BatchPaymentProps) {
  const {
    isLoading,
    isSaving,
    isExpired,
    preparePaymentResult,
    preparePayment,
    submitBatch,
    goBack,
  } = hook
  const t = useTranslations('batch')
  const tFlow = useTranslations('paymentFlow')
  const locale = useLocale()

  const [selectedMethod, setSelectedMethod] = useState<string | null>(null)
  const [phoneNumber, setPhoneNumber] = useState('')
  const [providerCode, setProviderCode] = useState<string | null>(null)
  const [isPreparing, setIsPreparing] = useState(false)
  const [submitError, setSubmitError] = useState<string | null>(null)
  const [retryCount, setRetryCount] = useState(0)

  // Reset retry count + wallet choice when payment method changes
  useEffect(() => {
    setRetryCount(0)
    setSubmitError(null)
    setProviderCode(null)
  }, [selectedMethod])

  // Routed method list (F6b) — empty when the API sent none: nothing offered
  const offeredMethods = useMemo(
    () => preparePaymentResult?.paymentMethods ?? [],
    [preparePaymentResult],
  )
  const selectedMethodInfo = useMemo(
    () => offeredMethods.find((m) => m.code === selectedMethod) ?? null,
    [offeredMethods, selectedMethod],
  )

  // Auto-prepare on mount
  useEffect(() => {
    if (!preparePaymentResult) {
      setIsPreparing(true)
      preparePayment().finally(() => setIsPreparing(false))
    }
  }, [preparePaymentResult, preparePayment])

  // Free batch (F3): no method is sent, the backend creates no payment.
  // (only once the tariff is known — never before it is calculated)
  const isFree = !!preparePaymentResult && preparePaymentResult.totalAmount <= 0

  const handleFreeSubmit = async () => {
    setSubmitError(null)
    const outcome = await submitBatch({})
    if (outcome.ok) {
      toast.success(t('payment.freeSubmitted'))
      onSuccess(outcome.result.batchId)
    } else {
      // A total of 0 without a tariff explicitly configured at 0 is refused
      // by the backend (it may be a missing tariff, never sent unpaid).
      setSubmitError(
        outcome.code === 'TARIFF_NOT_CONFIGURED'
          ? t('payment.tariffNotConfigured')
          : outcome.message || t('payment.submitError'),
      )
    }
  }

  const handleSubmit = async () => {
    if (isExpired) {
      setSubmitError(t('payment.sessionExpired'))
      return
    }
    if (isFree) {
      await handleFreeSubmit()
      return
    }
    if (!selectedMethod) return

    // Only a method of the routed list; wallet / phone per its routing
    if (!selectedMethodInfo) return
    if (!canSubmitElectronic(selectedMethodInfo, providerCode, phoneNumber)) return

    setSubmitError(null)

    const outcome = await submitBatch({
      paymentMethod: selectedMethod,
      phoneNumber: phoneToSend(selectedMethodInfo, phoneNumber),
      providerCode: providerCodeToSend(selectedMethodInfo, providerCode),
    })

    if (outcome.ok) {
      const { result } = outcome
      // Mobile wallet (phone approval / merchant code): the batch page polls
      // the BATCH payment status (one provider transaction for all its
      // requests, F3). Only the masked phone is handed over.
      storeMaskedPhone(result.batchId, result.instructions?.payerPhoneMasked)
      onSuccess(result.batchId, result.redirectUrl)
    } else {
      setSubmitError(
        isRoutingErrorCode(outcome.code)
          ? tFlow(`errors.${outcome.code}`)
          : outcome.message || t('payment.sessionExpired'),
      )
      setRetryCount((c) => c + 1)
    }
  }

  const handleRetry = () => {
    setSubmitError(null)
    handleSubmit()
  }

  const handleSwitchToCash = () => {
    setSubmitError(null)
    setSelectedMethod('cash')
  }

  // Loading state
  if (isPreparing || (isLoading && !preparePaymentResult)) {
    return (
      <div className="flex items-center justify-center py-12">
        <Loader2 className="h-6 w-6 animate-spin text-blue-500" />
        <span className="ml-2 text-gray-500">{t('payment.calculatingTariff')}</span>
      </div>
    )
  }

  if (!preparePaymentResult) {
    return (
      <Alert variant="destructive">
        <AlertCircle className="h-4 w-4" />
        <AlertDescription>
          {t('payment.tariffError')}
        </AlertDescription>
      </Alert>
    )
  }

  const {
    readyCount,
    excludedCount,
    excludedBeneficiaries,
    totalAmount,
    perItemAmount,
    currency,
  } = preparePaymentResult

  const formatAmount = (amount: number) =>
    new Intl.NumberFormat(locale === 'fr' ? 'fr-FR' : locale === 'en' ? 'en-US' : 'es-GQ', {
      style: 'currency',
      currency: currency,
      minimumFractionDigits: 0,
    }).format(amount)

  // Payment method labels from i18n (batch.payment.method_* in all 3 languages)
  // (unknown codes fall back to the backend's own label for the locale)
  const isLabelled = (code: string) => (LABELLED_METHODS as readonly string[]).includes(code)
  const getMethodLabel = (m: (typeof offeredMethods)[number]): string =>
    isLabelled(m.code) ? t(`payment.method_${m.code}`) : citizenMethodLabel(m, locale)
  const getMethodDescription = (code: string): string =>
    isLabelled(code) ? t(`payment.methodDesc_${code}`) : ''
  const cashOffered = offeredMethods.some((m) => m.code === 'cash')

  return (
    <div className="space-y-6">
      <div className="flex items-center gap-2">
        <CreditCard className="h-5 w-5 text-blue-600" />
        <h2 className="text-lg font-semibold">{t('payment.title')}</h2>
      </div>

      {/* Summary */}
      <Card>
        <CardHeader className="pb-3">
          <CardTitle className="text-base">{t('payment.summary')}</CardTitle>
        </CardHeader>
        <CardContent className="space-y-3">
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-2">
              <Users className="h-4 w-4 text-green-600" />
              <span className="text-sm">{t('payment.readyBeneficiaries')}</span>
            </div>
            <Badge className="bg-green-100 text-green-700">
              {readyCount}
            </Badge>
          </div>

          {excludedCount > 0 && (
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-2">
                <UserX className="h-4 w-4 text-red-500" />
                <span className="text-sm">{t('payment.excluded')}</span>
              </div>
              <Badge className="bg-red-100 text-red-700">
                {excludedCount}
              </Badge>
            </div>
          )}

          {perItemAmount !== null && (
            <div className="flex items-center justify-between text-sm text-gray-500">
              <span>{t('payment.perItem')}</span>
              <span>{formatAmount(perItemAmount)}</span>
            </div>
          )}

          <div className="border-t pt-3 flex items-center justify-between">
            <span className="font-semibold">{t('payment.totalToPay')}</span>
            <span className="text-xl font-bold text-blue-600">
              {formatAmount(totalAmount)}
            </span>
          </div>
        </CardContent>
      </Card>

      {/* Excluded beneficiaries warning */}
      {excludedCount > 0 && (
        <Alert className="border-amber-200 bg-amber-50">
          <AlertCircle className="h-4 w-4 text-amber-600" />
          <AlertDescription className="text-amber-700">
            <p className="font-medium mb-1">
              {excludedCount} {t('payment.excludedWarning')}:
            </p>
            <ul className="text-xs space-y-0.5">
              {excludedBeneficiaries.slice(0, 5).map((b) => (
                <li key={b.id}>
                  {b.name} {'\u2014'} {b.reason}
                </li>
              ))}
              {excludedBeneficiaries.length > 5 && (
                <li>
                  ... +{excludedBeneficiaries.length - 5}
                </li>
              )}
            </ul>
          </AlertDescription>
        </Alert>
      )}

      {/* Payment method selection */}
      {totalAmount > 0 && (
        <div className="space-y-3">
          <Label>{t('payment.selectMethod')}</Label>
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
            {offeredMethods.map((method) => {
              const Icon = PAYMENT_METHOD_ICONS[method.code] || CreditCard
              const isSelected = selectedMethod === method.code

              return (
                <button
                  key={method.code}
                  type="button"
                  aria-pressed={isSelected}
                  className={`flex items-center gap-3 p-4 border rounded-lg text-left transition-all ${
                    isSelected
                      ? 'border-blue-500 bg-blue-50 ring-2 ring-blue-200'
                      : 'hover:border-gray-300'
                  }`}
                  onClick={() => setSelectedMethod(method.code)}
                >
                  <Icon
                    className={`h-5 w-5 ${
                      isSelected ? 'text-blue-600' : 'text-gray-400'
                    }`}
                  />
                  <div>
                    <p className="text-sm font-medium">{getMethodLabel(method)}</p>
                    <p className="text-xs text-gray-400">
                      {getMethodDescription(method.code)}
                    </p>
                  </div>
                  {isSelected && (
                    <CheckCircle className="h-4 w-4 text-blue-500 ml-auto" />
                  )}
                </button>
              )
            })}
          </div>
        </div>
      )}

      {/* Wallet choice + payer phone, per the routed method (F6b) */}
      <WalletProviderFields
        method={selectedMethodInfo}
        providerCode={providerCode}
        onProviderChange={setProviderCode}
        phone={phoneNumber}
        onPhoneChange={setPhoneNumber}
        disabled={isSaving}
        idPrefix="batch-payment"
      />

      {/* Error with retry + switch-to-cash */}
      {submitError && (
        <Alert variant="destructive">
          <AlertCircle className="h-4 w-4" />
          <AlertDescription>
            <p className="font-medium mb-2">{submitError}</p>
            <div className="flex gap-2 mt-2">
              {retryCount < 3 && (
                <Button
                  size="sm"
                  variant="outline"
                  onClick={handleRetry}
                  disabled={isSaving}
                  className="text-xs"
                >
                  <RefreshCw className="h-3 w-3 mr-1" />
                  {t('payment.retry')}
                </Button>
              )}
              {!isFree && selectedMethod !== 'cash' && cashOffered && (
                <Button
                  size="sm"
                  variant="outline"
                  onClick={handleSwitchToCash}
                  disabled={isSaving}
                  className="text-xs"
                >
                  <Banknote className="h-3 w-3 mr-1" />
                  {t('payment.switchToCash')}
                </Button>
              )}
            </div>
          </AlertDescription>
        </Alert>
      )}

      {/* Actions */}
      <div className="flex justify-between pt-4">
        <Button variant="outline" onClick={goBack}>
          {t('wizard.previous')}
        </Button>
        <Button
          onClick={handleSubmit}
          disabled={
            isSaving ||
            (totalAmount > 0 &&
              (!selectedMethodInfo ||
                !canSubmitElectronic(selectedMethodInfo, providerCode, phoneNumber)))
          }
          size="lg"
        >
          {isSaving ? (
            <>
              <Loader2 className="h-4 w-4 animate-spin mr-2" />
              {t('payment.processing')}
            </>
          ) : isFree ? (
            <>
              {t('payment.sendRequests')}
              <ArrowRight className="h-4 w-4 ml-2" />
            </>
          ) : (
            <>
              {t('payment.pay')} {formatAmount(totalAmount)}
              <ArrowRight className="h-4 w-4 ml-2" />
            </>
          )}
        </Button>
      </div>
    </div>
  )
}
