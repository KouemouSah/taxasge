'use client'

/**
 * Payment method choice for a licence payment (full or one tranche):
 * mobile money (BANGE gateway, phone required) or cash at the single
 * counter (slip with QR, validated by a treasury agent).
 */

import { Landmark, Smartphone } from 'lucide-react'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { toLang } from '../utils/format'

export const LICENCE_PAYMENT_METHODS = ['mobile_money', 'cash'] as const
export type LicencePaymentMethod = (typeof LICENCE_PAYMENT_METHODS)[number]

/** Same rule as the backend (+240 optional, 9 digits once separators are removed). */
export function isValidGqPhone(phone: string): boolean {
  return /^(\+?240)?\d{9}$/.test(phone.replace(/[\s\-()]/g, ''))
}

export function canSubmitMethod(method: string | null, phone: string): boolean {
  if (!method) return false
  return method !== 'mobile_money' || isValidGqPhone(phone)
}

const labels = {
  title: { es: 'Método de pago', fr: 'Méthode de paiement', en: 'Payment method' },
  mobile_money: { es: 'Mobile Money (BANGE)', fr: 'Mobile Money (BANGE)', en: 'Mobile Money (BANGE)' },
  mobile_moneyDesc: {
    es: 'Pago instantáneo con su wallet BANGE',
    fr: 'Paiement instantané avec votre portefeuille BANGE',
    en: 'Instant payment with your BANGE wallet',
  },
  cash: { es: 'Pago en ventanilla (efectivo)', fr: 'Paiement au guichet (espèces)', en: 'Counter payment (cash)' },
  cashDesc: {
    es: 'Presente el comprobante con QR en la ventanilla del Tesoro',
    fr: 'Présentez le justificatif avec QR au guichet du Trésor',
    en: 'Present the QR slip at the Treasury counter',
  },
  phone: { es: 'Número de teléfono', fr: 'Numéro de téléphone', en: 'Phone number' },
  phoneInvalid: {
    es: 'Número inválido: 9 cifras, con o sin +240',
    fr: 'Numéro invalide : 9 chiffres, avec ou sans +240',
    en: 'Invalid number: 9 digits, with or without +240',
  },
} as const

const ICONS: Record<LicencePaymentMethod, typeof Smartphone> = {
  mobile_money: Smartphone,
  cash: Landmark,
}

interface PaymentMethodSelectorProps {
  method: string | null
  phone: string
  onMethodChange: (method: LicencePaymentMethod) => void
  onPhoneChange: (phone: string) => void
  locale: string
  idPrefix?: string
}

export function PaymentMethodSelector({
  method, phone, onMethodChange, onPhoneChange, locale, idPrefix = 'pm',
}: PaymentMethodSelectorProps) {
  const lang = toLang(locale)
  const phoneId = `${idPrefix}-phone`
  const showPhoneError = method === 'mobile_money' && phone.length > 0 && !isValidGqPhone(phone)

  return (
    <div className="space-y-3">
      <h3 className="text-sm font-medium">{labels.title[lang]}</h3>
      <div role="radiogroup" aria-label={labels.title[lang]} className="grid gap-2 sm:grid-cols-2">
        {LICENCE_PAYMENT_METHODS.map(id => {
          const Icon = ICONS[id]
          const selected = method === id
          return (
            <button
              key={id}
              type="button"
              role="radio"
              aria-checked={selected}
              onClick={() => onMethodChange(id)}
              className={`flex min-h-11 items-start gap-3 rounded-lg border p-3 text-left transition-colors ${
                selected ? 'border-primary bg-primary/5' : 'border-border hover:border-primary/30'
              }`}
            >
              <Icon className={`mt-0.5 h-5 w-5 shrink-0 ${selected ? 'text-primary' : 'text-muted-foreground'}`} />
              <span>
                <span className="block text-sm font-medium">{labels[id][lang]}</span>
                <span className="block text-xs text-muted-foreground">{labels[`${id}Desc`][lang]}</span>
              </span>
            </button>
          )
        })}
      </div>

      {method === 'mobile_money' && (
        <div className="space-y-1">
          <Label htmlFor={phoneId}>{labels.phone[lang]}</Label>
          <Input
            id={phoneId}
            type="tel"
            inputMode="tel"
            autoComplete="tel"
            value={phone}
            onChange={e => onPhoneChange(e.target.value)}
            placeholder="+240 XXX XXX XXX"
            aria-invalid={showPhoneError}
            aria-describedby={showPhoneError ? `${phoneId}-err` : undefined}
          />
          {showPhoneError && (
            <p id={`${phoneId}-err`} className="text-xs text-destructive">{labels.phoneInvalid[lang]}</p>
          )}
        </div>
      )}
    </div>
  )
}
