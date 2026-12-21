'use client'

/**
 * Batch payment panel (phase F3) — shown on the batch detail page while the
 * batch is paid electronically (PAYMENT_PENDING, no counter payment) or
 * after its payment failed (PAYMENT_FAILED).
 *
 * - Waiting: polls GET /batch-requests/{id}/payment-status (3 s × 20 then
 *   10 s, until the phone deadline + 15 s, cap 30 min — shared contract of
 *   modules/payments/utils/payment-flow.ts). The server re-checks the
 *   provider (throttled). Wallet instructions (merchant code, reference,
 *   USSD) come ONLY from that response, never from the URL.
 * - Failed / expired: the citizen chooses a routed method again and pays
 *   (POST /batch-requests/{id}/retry-payment).
 * - Paid: `onSettled` reloads the batch (the panel disappears).
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useLocale, useTranslations } from 'next-intl'
import {
  Check,
  CheckCircle,
  Clock,
  Copy,
  CreditCard,
  Loader2,
  RefreshCw,
  Smartphone,
  TimerOff,
  XCircle,
} from 'lucide-react'
import { toast } from 'sonner'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import { Alert, AlertDescription } from '@/components/ui/alert'
import { WalletProviderFields } from '@/modules/payments/components/WalletProviderFields'
import { citizenMethodLabel, isRoutingErrorCode } from '@/modules/payments/types/routing'
import type { CitizenPaymentMethod, PaymentInstructions } from '@/modules/payments/types/routing'
import {
  canSubmitElectronic,
  displayableInstructions,
  formatCountdown,
  phoneToSend,
  pollDelayMs,
  providerCodeToSend,
  readMaskedPhone,
  secondsLeft,
  storeMaskedPhone,
  WAIT_STORAGE_PREFIX,
} from '@/modules/payments/utils/payment-flow'
import { batchApi, type BatchApiError } from '../services/batch-api'
import { BatchStatus, type BatchPaymentStatus } from '../types'
import { batchPollOutcome } from '../utils/batch-payment-poll'

type PanelState = 'loading' | 'waiting' | 'pending' | 'failed' | 'expired' | 'error'

interface BatchPaymentPanelProps {
  batchId: string
  /** Batch status as loaded by the detail page */
  batchStatus: BatchStatus
  /** Called once the batch is paid or moved to a counter payment (reload) */
  onSettled: () => void
}

export function BatchPaymentPanel({ batchId, batchStatus, onSettled }: BatchPaymentPanelProps) {
  const t = useTranslations('batch')
  const tResult = useTranslations('paymentResult')
  const tFlow = useTranslations('paymentFlow')
  const locale = useLocale()

  const [state, setState] = useState<PanelState>('loading')
  const [status, setStatus] = useState<BatchPaymentStatus | null>(null)
  const [instructions, setInstructions] = useState<PaymentInstructions | null>(null)
  const [now, setNow] = useState(() => Date.now())
  const [maskedPhone, setMaskedPhone] = useState<string | null>(null)
  const [copied, setCopied] = useState<string | null>(null)
  const [selectedMethod, setSelectedMethod] = useState<string | null>(null)
  const [providerCode, setProviderCode] = useState<string | null>(null)
  const [phoneNumber, setPhoneNumber] = useState('')
  const [retrying, setRetrying] = useState(false)
  const [retryError, setRetryError] = useState<string | null>(null)
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const expiresRef = useRef<string | null>(null)

  const stop = useCallback(() => {
    if (timerRef.current) clearTimeout(timerRef.current)
    timerRef.current = null
  }, [])

  const clearPhone = useCallback(() => {
    try {
      window.sessionStorage.removeItem(`${WAIT_STORAGE_PREFIX}${batchId}`)
    } catch {
      /* storage disabled */
    }
  }, [batchId])

  const startPolling = useCallback(() => {
    stop()
    const startedAt = Date.now()
    let attempt = 0
    const poll = async () => {
      attempt++
      try {
        const s = await batchApi.getPaymentStatus(batchId)
        if (s.expiresAt) expiresRef.current = s.expiresAt
        setStatus(s)
        setInstructions(displayableInstructions(s.instructions))
        const outcome = batchPollOutcome(s, {
          attempt,
          now: Date.now(),
          startedAt,
          expiresAt: expiresRef.current,
        })
        if (outcome === 'success') {
          clearPhone()
          toast.success(tResult('success'))
          onSettled()
          return
        }
        if (outcome === 'failed' || outcome === 'expired') {
          clearPhone()
          setState(outcome)
          return
        }
        if (outcome === 'timeout') {
          setState('pending')
          return
        }
        setState('waiting')
      } catch {
        // Transient API error: the next poll decides (cap enforced below).
        if (Date.now() - startedAt >= 30 * 60_000) {
          setState('error')
          return
        }
      }
      timerRef.current = setTimeout(poll, pollDelayMs(attempt))
    }
    poll()
  }, [batchId, clearPhone, onSettled, stop, tResult])

  useEffect(() => {
    setMaskedPhone(readMaskedPhone(batchId))
    startPolling()
    return stop
    // batchStatus: a reload of the batch restarts the panel
  }, [batchId, batchStatus, startPolling, stop])

  // Live countdown of a phone approval request
  const counting = state === 'waiting' && status?.gatewayFlow === 'push_request' && !!status?.expiresAt
  useEffect(() => {
    if (!counting) return
    const id = setInterval(() => setNow(Date.now()), 1000)
    return () => clearInterval(id)
  }, [counting])

  const methods: CitizenPaymentMethod[] = useMemo(() => status?.paymentMethods ?? [], [status])
  const methodInfo = useMemo(
    () => methods.find((m) => m.code === selectedMethod) ?? null,
    [methods, selectedMethod],
  )

  useEffect(() => {
    setProviderCode(null)
    setRetryError(null)
  }, [selectedMethod])

  const formatAmount = (amount: number | null | undefined, currency: string) =>
    amount === null || amount === undefined
      ? ''
      : new Intl.NumberFormat(locale === 'fr' ? 'fr-FR' : locale === 'en' ? 'en-US' : 'es-GQ', {
          style: 'currency',
          currency,
          minimumFractionDigits: 0,
        }).format(amount)

  const handleRetry = async () => {
    if (!selectedMethod || !methodInfo || !canSubmitElectronic(methodInfo, providerCode, phoneNumber)) return
    setRetrying(true)
    setRetryError(null)
    try {
      const result = await batchApi.retryPayment(batchId, {
        paymentMethod: selectedMethod,
        phoneNumber: phoneToSend(methodInfo, phoneNumber),
        providerCode: providerCodeToSend(methodInfo, providerCode),
      })
      toast.success(t('paymentStatus.retryStarted'))
      if (result.redirectUrl) {
        window.location.href = result.redirectUrl
        return
      }
      storeMaskedPhone(batchId, result.instructions?.payerPhoneMasked)
      setMaskedPhone(readMaskedPhone(batchId))
      // The batch is PAYMENT_PENDING again: the detail page reloads it —
      // counter payment → slip (panel closes), wallet → the panel restarts
      // polling on the new batch status.
      setState('loading')
      onSettled()
    } catch (e) {
      const err = e as BatchApiError
      setRetryError(
        isRoutingErrorCode(err.code) ? tFlow(`errors.${err.code}`) : err.message || t('paymentStatus.retryError'),
      )
    } finally {
      setRetrying(false)
    }
  }

  const copy = useCallback(async (key: string, value: string) => {
    try {
      await navigator.clipboard.writeText(value)
      setCopied(key)
      setTimeout(() => setCopied((c) => (c === key ? null : c)), 2000)
    } catch {
      setCopied(null)
    }
  }, [])

  const flow = status?.gatewayFlow ?? null
  const left = secondsLeft(status?.expiresAt, now)
  const payerWithCodes = flow === 'payer_initiated' && !!instructions
  const codes = instructions
    ? [
        instructions.merchantCode ? { key: 'merchant', label: tResult('merchantCode'), value: instructions.merchantCode } : null,
        instructions.paymentReference ? { key: 'ref', label: tResult('reference'), value: instructions.paymentReference } : null,
        instructions.ussdCode ? { key: 'ussd', label: tResult('ussdCode'), value: instructions.ussdCode } : null,
      ].filter((c): c is { key: string; label: string; value: string } => c !== null)
    : []

  const header = (() => {
    switch (state) {
      case 'waiting':
        return {
          icon: <Smartphone className="h-6 w-6 text-primary" aria-hidden />,
          bg: 'bg-primary/10',
          title:
            flow === 'push_request' ? tResult('pushTitle') : payerWithCodes ? tResult('payerTitle') : tResult('waiting'),
          subtitle:
            flow === 'push_request'
              ? maskedPhone
                ? tResult('pushSubtitlePhone', { phone: maskedPhone })
                : tResult('pushSubtitle')
              : payerWithCodes
                ? tResult('payerSubtitle')
                : tResult('loadingSubtitle'),
        }
      case 'pending':
        return {
          icon: <Clock className="h-6 w-6 text-warning-subtle-foreground" aria-hidden />,
          bg: 'bg-warning-subtle',
          title: tResult('pending'),
          subtitle: tResult('pendingSubtitle'),
        }
      case 'failed':
        return {
          icon: <XCircle className="h-6 w-6 text-destructive-subtle-foreground" aria-hidden />,
          bg: 'bg-destructive-subtle',
          title: tResult('failed'),
          subtitle: t('paymentStatus.failedHint'),
        }
      case 'expired':
        return {
          icon: <TimerOff className="h-6 w-6 text-warning-subtle-foreground" aria-hidden />,
          bg: 'bg-warning-subtle',
          title: tResult('expired'),
          subtitle: tResult('expiredSubtitle'),
        }
      case 'error':
        return {
          icon: <XCircle className="h-6 w-6 text-muted-foreground" aria-hidden />,
          bg: 'bg-muted',
          title: tResult('error'),
          subtitle: tResult('errorSubtitle'),
        }
      default:
        return {
          icon: <Loader2 className="h-6 w-6 animate-spin text-primary" aria-hidden />,
          bg: 'bg-primary/10',
          title: tResult('loading'),
          subtitle: tResult('loadingSubtitle'),
        }
    }
  })()

  const canPayAgain = (state === 'failed' || state === 'expired') && !!status?.canRetry

  return (
    <Card>
      <CardHeader className="pb-2">
        <CardTitle className="flex items-center gap-2 text-sm">
          <CreditCard className="h-4 w-4 text-primary" aria-hidden />
          {t('paymentStatus.title')}
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-4">
        <div className="flex items-start gap-3" aria-live="polite">
          <div className={`flex h-11 w-11 shrink-0 items-center justify-center rounded-full ${header.bg}`}>
            {header.icon}
          </div>
          <div className="min-w-0 space-y-1">
            <p className="font-semibold">{header.title}</p>
            <p className="text-sm text-muted-foreground">{header.subtitle}</p>
            {counting && left !== null && (
              <p className="font-mono text-lg font-semibold tabular-nums" role="timer">
                {tResult('timeLeft', { time: formatCountdown(left) })}
              </p>
            )}
          </div>
        </div>

        {state === 'waiting' && codes.length > 0 && (
          <dl className="grid gap-2 rounded-lg border p-3 text-sm sm:grid-cols-3">
            {codes.map((c) => (
              <div key={c.key} className="flex items-center justify-between gap-2">
                <div className="min-w-0">
                  <dt className="text-xs text-muted-foreground">{c.label}</dt>
                  <dd className="break-all font-mono font-semibold">{c.value}</dd>
                </div>
                <Button
                  variant="outline"
                  size="icon"
                  className="h-11 w-11 shrink-0"
                  onClick={() => copy(c.key, c.value)}
                  aria-label={tResult('copy', { label: c.label })}
                >
                  {copied === c.key ? <Check className="h-4 w-4" aria-hidden /> : <Copy className="h-4 w-4" aria-hidden />}
                </Button>
              </div>
            ))}
            {copied && <p className="text-xs text-muted-foreground" role="status">{tResult('copied')}</p>}
          </dl>
        )}

        {(state === 'pending' || state === 'error') && (
          <Button variant="outline" onClick={startPolling}>
            <RefreshCw className="mr-2 h-4 w-4" aria-hidden />
            {tResult('retry')}
          </Button>
        )}

        {canPayAgain && (
          <div className="space-y-3">
            {methods.length === 0 ? (
              <p className="text-sm text-muted-foreground">{t('paymentStatus.noMethod')}</p>
            ) : (
              <>
                <p className="text-sm font-medium">{t('payment.selectMethod')}</p>
                <div className="grid grid-cols-1 gap-2 sm:grid-cols-3" role="group">
                  {methods.map((m) => {
                    const isSelected = selectedMethod === m.code
                    return (
                      <button
                        key={m.code}
                        type="button"
                        aria-pressed={isSelected}
                        onClick={() => setSelectedMethod(m.code)}
                        className={`flex min-h-11 items-center gap-2 rounded-lg border p-3 text-left text-sm transition-colors ${
                          isSelected ? 'border-primary bg-primary/10 ring-2 ring-primary/30' : 'hover:border-primary/50'
                        }`}
                      >
                        {isSelected && <CheckCircle className="h-4 w-4 text-primary" aria-hidden />}
                        <span className="font-medium">{citizenMethodLabel(m, locale)}</span>
                      </button>
                    )
                  })}
                </div>
                <WalletProviderFields
                  method={methodInfo}
                  providerCode={providerCode}
                  onProviderChange={setProviderCode}
                  phone={phoneNumber}
                  onPhoneChange={setPhoneNumber}
                  disabled={retrying}
                  idPrefix="batch-retry"
                />
                {retryError && (
                  <Alert variant="destructive">
                    <XCircle className="h-4 w-4" aria-hidden />
                    <AlertDescription>{retryError}</AlertDescription>
                  </Alert>
                )}
                <Button
                  onClick={handleRetry}
                  disabled={retrying || !methodInfo || !canSubmitElectronic(methodInfo, providerCode, phoneNumber)}
                >
                  {retrying ? (
                    <Loader2 className="mr-2 h-4 w-4 animate-spin" aria-hidden />
                  ) : (
                    <RefreshCw className="mr-2 h-4 w-4" aria-hidden />
                  )}
                  {t('paymentStatus.payAgain', { amount: formatAmount(status?.amount, status?.currency ?? 'XAF') })}
                </Button>
              </>
            )}
          </div>
        )}
      </CardContent>
    </Card>
  )
}
