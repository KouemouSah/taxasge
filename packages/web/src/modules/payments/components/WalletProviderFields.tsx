'use client'

/**
 * Wallet choice + payer phone for an electronic payment method (phase F6b).
 *
 * - several wallets serve the method (requiresProviderChoice) → accessible
 *   radio group; the parent sends `provider_code` (see providerCodeToSend);
 * - a serving wallet pushes an approval request (requiresPhone) → phone
 *   input checked with the shared GQ rule (utils/gq-phone).
 * Renders nothing when neither applies (one redirect provider, cash, …).
 */

import { useTranslations } from 'next-intl'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { RadioGroup, RadioGroupItem } from '@/components/ui/radio-group'
import type { PaymentFlow } from '../types/routing'
import { isValidGqPhone } from '../utils/gq-phone'
import type { ElectronicMethodInfo } from '../utils/payment-flow'

interface WalletProviderFieldsProps {
  method: ElectronicMethodInfo | null | undefined
  providerCode: string | null
  onProviderChange: (code: string) => void
  phone: string
  onPhoneChange: (phone: string) => void
  disabled?: boolean
  idPrefix?: string
}

const FLOW_KEY: Record<PaymentFlow, string> = {
  redirect: 'flowRedirect',
  push_request: 'flowPush',
  payer_initiated: 'flowPayerInitiated',
}

export function WalletProviderFields({
  method,
  providerCode,
  onProviderChange,
  phone,
  onPhoneChange,
  disabled = false,
  idPrefix = 'wallet',
}: WalletProviderFieldsProps) {
  const t = useTranslations('paymentFlow')
  if (!method) return null
  const providers = method.providers ?? []
  const showChoice = !!method.requiresProviderChoice && providers.length > 0
  const showPhone = !!method.requiresPhone
  if (!showChoice && !showPhone) return null

  const phoneId = `${idPrefix}-phone`
  const phoneErrorId = `${phoneId}-error`
  const phoneInvalid = showPhone && phone.trim().length > 0 && !isValidGqPhone(phone)

  return (
    <div className="space-y-3">
      {showChoice && (
        <fieldset className="space-y-2">
          <legend className="text-sm font-medium">{t('walletLabel')}</legend>
          <RadioGroup
            value={providerCode ?? ''}
            onValueChange={onProviderChange}
            disabled={disabled}
            aria-label={t('walletLabel')}
            className="grid gap-2 sm:grid-cols-2"
          >
            {providers.map((p) => {
              const itemId = `${idPrefix}-${p.code}`
              const selected = providerCode === p.code
              return (
                <Label
                  key={p.code}
                  htmlFor={itemId}
                  className={`flex min-h-11 cursor-pointer items-center gap-3 rounded-lg border p-3 ${
                    selected ? 'border-primary bg-primary/5' : 'border-border hover:border-primary/40'
                  }`}
                >
                  <RadioGroupItem value={p.code} id={itemId} />
                  <span>
                    <span className="block text-sm font-medium">{p.name}</span>
                    <span className="block text-xs font-normal text-muted-foreground">{t(FLOW_KEY[p.flow])}</span>
                  </span>
                </Label>
              )
            })}
          </RadioGroup>
          {!providerCode && <p className="text-xs text-muted-foreground">{t('walletHint')}</p>}
        </fieldset>
      )}

      {showPhone && (
        <div className="space-y-1">
          <Label htmlFor={phoneId}>{t('phoneLabel')}</Label>
          <Input
            id={phoneId}
            type="tel"
            inputMode="tel"
            autoComplete="tel"
            value={phone}
            onChange={(e) => onPhoneChange(e.target.value)}
            placeholder="+240 222 123 456"
            disabled={disabled}
            className="max-w-xs"
            aria-invalid={phoneInvalid}
            aria-describedby={phoneInvalid ? phoneErrorId : `${phoneId}-hint`}
          />
          {phoneInvalid ? (
            <p id={phoneErrorId} className="text-xs text-destructive">{t('errors.PHONE_INVALID')}</p>
          ) : (
            <p id={`${phoneId}-hint`} className="text-xs text-muted-foreground">{t('phoneHint')}</p>
          )}
        </div>
      )}
    </div>
  )
}
