'use client'

/**
 * Electronic payment result / waiting screen.
 *
 * Reached in two ways:
 * 1. Bank checkout return (`redirect` flow): the provider sends the payer
 *    back here (optionally with ?status=failed|cancelled|error).
 * 2. Mobile wallet flows (phase F6b) — no checkout page, the initiating
 *    screen navigates here (see modules/payments/utils/payment-flow.ts):
 *    - ?flow=push_request: the payer approves the request on the phone
 *      before the deadline (live countdown; masked phone from sessionStorage);
 *    - ?flow=payer_initiated: the payer pays from the wallet with the
 *      merchant code + reference (+ USSD), with copy buttons.
 *    ?back is the (allow-listed) page "Try again" returns to.
 *
 * Security: ?flow is only a display hint. Merchant code / reference / USSD
 * and the deadline come ONLY from the status poll (instructions rebuilt
 * server-side from the payment row + provider profile) — never from the
 * URL, so a crafted link cannot show an attacker's merchant code. Without
 * server instructions the screen shows the generic waiting state.
 *
 * Polls GET /service-requests/{id}/payment/status every 3 s (the server
 * re-checks the provider, throttled, and cancels an expired phone request).
 * Stops on completed (success), failed, or a cancelled latest payment
 * (expired → "Try again"); a phone request keeps being polled until its
 * deadline, otherwise polling gives up after 60 s ("still processing").
 */

import { useState, useEffect, useCallback, useRef, useMemo } from 'react'
import { useParams, useRouter, useSearchParams } from 'next/navigation'
import { useTranslations } from 'next-intl'
import { Button } from '@/components/ui/button'
import { Card, CardContent } from '@/components/ui/card'
import {
  Loader2,
  CheckCircle,
  XCircle,
  Clock,
  ArrowRight,
  RefreshCw,
  Smartphone,
  Copy,
  Check,
  TimerOff,
} from 'lucide-react'
import { serviceRequestsApi } from '@/modules/service-requests/services/api'
import type { PaymentFlow, PaymentInstructions } from '@/modules/payments/types/routing'
import {
  displayableInstructions,
  EXPIRY_GRACE_MS,
  formatCountdown,
  parseWaitParams,
  MAX_WAIT_MS,
  pollDelayMs,
  pollOutcome,
  readMaskedPhone,
  secondsLeft,
  WAIT_STORAGE_PREFIX,
} from '@/modules/payments/utils/payment-flow'

// ============================================================================
// CONSTANTS
// ============================================================================

const MAX_POLL_ATTEMPTS = 20 // ~60 s when no server deadline is running
const INITIAL_DELAY_MS = 2000 // Wait for webhook to process

type PaymentState = 'loading' | 'waiting' | 'success' | 'pending' | 'failed' | 'expired' | 'error'

// ============================================================================
// PAGE COMPONENT
// ============================================================================

export default function PaymentResultPage() {
  const params = useParams()
  const router = useRouter()
  const searchParams = useSearchParams()
  const requestId = params.id as string
  const locale = (params.locale as string) || 'es'
  const t = useTranslations('paymentResult')

  const wait = useMemo(() => parseWaitParams(searchParams), [searchParams])
  const bangeStatus = searchParams.get('status')
  const isGatewayFailure = !wait && (bangeStatus === 'failed' || bangeStatus === 'cancelled' || bangeStatus === 'error')

  const [state, setState] = useState<PaymentState>(wait ? 'waiting' : 'loading')
  const [amount, setAmount] = useState<{ value: number; currency: string } | null>(null)
  const [expiresAt, setExpiresAt] = useState<string | null>(null)
  const [instructions, setInstructions] = useState<PaymentInstructions | null>(null)
  const [serverFlow, setServerFlow] = useState<PaymentFlow | null>(null)
  const [now, setNow] = useState(() => Date.now())
  const [maskedPhone, setMaskedPhone] = useState<string | null>(null)
  const [copied, setCopied] = useState<string | null>(null)
  const pollCountRef = useRef(0)
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const expiresRef = useRef<string | null>(null)

  // Masked phone handed over by the initiating screen (client only).
  useEffect(() => {
    if (wait) setMaskedPhone(readMaskedPhone(requestId))
  }, [wait, requestId])

  const finish = useCallback((next: PaymentState) => {
    setState(next)
    try {
      window.sessionStorage.removeItem(`${WAIT_STORAGE_PREFIX}${requestId}`)
    } catch {
      /* storage disabled */
    }
  }, [requestId])

  const startPolling = useCallback(() => {
    pollCountRef.current = 0
    const startedAt = Date.now()
    const poll = async () => {
      pollCountRef.current++
      const attempt = pollCountRef.current
      try {
        const s = await serviceRequestsApi.checkPaymentStatus(requestId)
        if (s.expiresAt) {
          expiresRef.current = s.expiresAt
          setExpiresAt(s.expiresAt)
        }
        // Server-side instructions only (null once the payment is closed)
        setInstructions(displayableInstructions(s.instructions))
        if (s.gatewayFlow) setServerFlow(s.gatewayFlow)
        const outcome = pollOutcome(s, {
          attempt,
          maxAttempts: MAX_POLL_ATTEMPTS,
          now: Date.now(),
          expiresAt: expiresRef.current,
          startedAt,
        })
        if (outcome === 'success') {
          if (s.amount) setAmount({ value: s.amount, currency: s.currency })
          finish('success')
          return
        }
        if (outcome === 'failed') return finish('failed')
        if (outcome === 'expired') return finish('expired')
        if (outcome === 'timeout') return setState('pending')
      } catch {
        // Transient API error: keep polling until the attempt budget is spent.
        const deadline = Date.parse(expiresRef.current ?? '')
        const now = Date.now()
        const deadlineRunning =
          !Number.isNaN(deadline) && now < deadline + EXPIRY_GRACE_MS && now - startedAt < MAX_WAIT_MS
        if (attempt >= MAX_POLL_ATTEMPTS && !deadlineRunning) {
          setState('error')
          return
        }
      }
      timerRef.current = setTimeout(poll, pollDelayMs(attempt))
    }
    timerRef.current = setTimeout(poll, INITIAL_DELAY_MS)
  }, [requestId, finish])

  useEffect(() => {
    if (isGatewayFailure) {
      setState('failed')
      return
    }
    startPolling()
    return () => {
      if (timerRef.current) clearTimeout(timerRef.current)
    }
  }, [isGatewayFailure, startPolling])

  // The server's flow wins over the URL hint once known.
  const flow = serverFlow ?? wait?.flow ?? null

  // Live countdown while a phone request is pending.
  const counting = state === 'waiting' && flow === 'push_request' && !!expiresAt
  useEffect(() => {
    if (!counting) return
    const id = setInterval(() => setNow(Date.now()), 1000)
    return () => clearInterval(id)
  }, [counting])

  const handleRecheck = useCallback(() => {
    setState(wait ? 'waiting' : 'loading')
    if (timerRef.current) clearTimeout(timerRef.current)
    startPolling()
  }, [startPolling, wait])

  const copy = useCallback(async (key: string, value: string) => {
    try {
      await navigator.clipboard.writeText(value)
      setCopied(key)
      setTimeout(() => setCopied((c) => (c === key ? null : c)), 2000)
    } catch {
      setCopied(null)
    }
  }, [])

  const navigateToRequest = () => router.push(`/${locale}/dashboard/service-requests/${requestId}`)
  const navigateToList = () => router.push(`/${locale}/dashboard/service-requests`)
  const tryAgain = () =>
    router.push(wait?.backPath ?? `/${locale}/dashboard/service-requests/${requestId}/wizard`)

  // ============================================================================
  // RENDER
  // ============================================================================

  const left = secondsLeft(expiresAt, now)
  // Payer-initiated without server instructions (yet): generic waiting state.
  const payerWithCodes = flow === 'payer_initiated' && !!instructions
  const waitingTitle =
    flow === 'push_request' ? t('pushTitle') : payerWithCodes ? t('payerTitle') : t('waiting')
  const waitingSubtitle =
    flow === 'push_request'
      ? maskedPhone
        ? t('pushSubtitlePhone', { phone: maskedPhone })
        : t('pushSubtitle')
      : payerWithCodes
        ? t('payerSubtitle')
        : t('loadingSubtitle')

  const stateConfig: Record<PaymentState, { icon: React.ReactNode; bg: string; title: string; subtitle: string }> = {
    loading: {
      icon: <Loader2 className="h-10 w-10 animate-spin text-primary" aria-hidden />,
      bg: 'bg-primary/10',
      title: t('loading'),
      subtitle: t('loadingSubtitle'),
    },
    waiting: {
      icon: <Smartphone className="h-10 w-10 text-primary" aria-hidden />,
      bg: 'bg-primary/10',
      title: waitingTitle,
      subtitle: waitingSubtitle,
    },
    success: {
      icon: <CheckCircle className="h-10 w-10 text-success-subtle-foreground" aria-hidden />,
      bg: 'bg-success-subtle',
      title: t('success'),
      subtitle: t('successSubtitle'),
    },
    pending: {
      icon: <Clock className="h-10 w-10 text-warning-subtle-foreground" aria-hidden />,
      bg: 'bg-warning-subtle',
      title: t('pending'),
      subtitle: t('pendingSubtitle'),
    },
    failed: {
      icon: <XCircle className="h-10 w-10 text-destructive-subtle-foreground" aria-hidden />,
      bg: 'bg-destructive-subtle',
      title: t('failed'),
      subtitle: t('failedSubtitle'),
    },
    expired: {
      icon: <TimerOff className="h-10 w-10 text-warning-subtle-foreground" aria-hidden />,
      bg: 'bg-warning-subtle',
      title: t('expired'),
      subtitle: t('expiredSubtitle'),
    },
    error: {
      icon: <XCircle className="h-10 w-10 text-muted-foreground" aria-hidden />,
      bg: 'bg-muted',
      title: t('error'),
      subtitle: t('errorSubtitle'),
    },
  }
  const config = stateConfig[state]

  const codes: Array<{ key: string; label: string; value: string }> = instructions
    ? [
        instructions.merchantCode ? { key: 'merchant', label: t('merchantCode'), value: instructions.merchantCode } : null,
        instructions.paymentReference ? { key: 'ref', label: t('reference'), value: instructions.paymentReference } : null,
        instructions.ussdCode ? { key: 'ussd', label: t('ussdCode'), value: instructions.ussdCode } : null,
      ].filter((c): c is { key: string; label: string; value: string } => c !== null)
    : []

  return (
    <div className="flex min-h-[60vh] items-center justify-center">
      <Card className="w-full max-w-md">
        <CardContent className="px-6 pb-6 pt-8">
          <div className="space-y-4 text-center">
            <div className={`mx-auto flex h-20 w-20 items-center justify-center rounded-full ${config.bg}`}>
              {config.icon}
            </div>

            <div className="space-y-2" aria-live="polite">
              <h2 className="text-xl font-semibold">{config.title}</h2>
              <p className="text-sm text-muted-foreground">{config.subtitle}</p>
            </div>

            {/* Phone approval countdown */}
            {counting && left !== null && (
              <p className="font-mono text-2xl font-semibold tabular-nums" role="timer">
                {t('timeLeft', { time: formatCountdown(left) })}
              </p>
            )}

            {/* Merchant code / reference / USSD for a payer-initiated wallet */}
            {state === 'waiting' && codes.length > 0 && (
              <dl className="space-y-2 rounded-lg border p-3 text-left text-sm">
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
                      aria-label={t('copy', { label: c.label })}
                    >
                      {copied === c.key ? <Check className="h-4 w-4" aria-hidden /> : <Copy className="h-4 w-4" aria-hidden />}
                    </Button>
                  </div>
                ))}
                {copied && <p className="text-xs text-muted-foreground" role="status">{t('copied')}</p>}
              </dl>
            )}

            {state === 'waiting' && (flow === 'push_request' || payerWithCodes) && (
              <p className="flex items-center justify-center gap-2 text-xs text-muted-foreground">
                <Loader2 className="h-3 w-3 animate-spin" aria-hidden /> {t('waiting')}
              </p>
            )}

            {state === 'success' && amount && (
              <div className="space-y-1 rounded-lg border p-3 text-sm">
                <div className="flex justify-between">
                  <span className="text-muted-foreground">{t('amount')}</span>
                  <span className="font-bold">
                    {amount.value.toLocaleString()} {amount.currency}
                  </span>
                </div>
              </div>
            )}

            <div className="flex flex-col gap-3 pt-4">
              {(state === 'expired' || state === 'failed') && (
                <Button onClick={tryAgain} className="w-full">
                  <RefreshCw className="mr-2 h-4 w-4" aria-hidden />
                  {t('tryAgain')}
                </Button>
              )}

              {(state === 'success' || state === 'pending' || state === 'failed' || state === 'expired') && (
                <Button
                  onClick={navigateToRequest}
                  variant={state === 'success' || state === 'pending' ? 'default' : 'outline'}
                  className="w-full"
                >
                  {t('viewRequest')}
                  <ArrowRight className="ml-2 h-4 w-4" aria-hidden />
                </Button>
              )}

              {(state === 'error' || state === 'pending') && (
                <Button variant="outline" onClick={handleRecheck} className="w-full">
                  <RefreshCw className="mr-2 h-4 w-4" aria-hidden />
                  {t('retry')}
                </Button>
              )}

              <Button variant="ghost" size="sm" onClick={navigateToList}>
                {t('goToList')}
              </Button>
            </div>
          </div>
        </CardContent>
      </Card>
    </div>
  )
}
