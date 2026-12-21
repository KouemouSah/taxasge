'use client'

/**
 * Payment method choice for a licence payment (full or one tranche):
 * every electronic method with a ready provider route (phase F6b — mobile
 * money, card, bank transfer) or cash at the single counter (slip with QR,
 * validated by a treasury agent).
 *
 * The methods come from GET /licenses/{id}/payment-options `payment_methods`
 * (single source of truth): an electronic method is offered only when it is
 * in that list; the wallet choice and the payer phone follow its serving
 * providers (WalletProviderFields); redirect methods open the provider
 * checkout (redirect_url). When the list could not be loaded, only the
 * counter (cash) is offered.
 */

import { Building2, CreditCard, Landmark, Smartphone } from 'lucide-react'
import { WalletProviderFields } from '@/modules/payments/components/WalletProviderFields'
import type { CitizenPaymentMethod } from '@/modules/payments/types/routing'
import { isValidGqPhone } from '@/modules/payments/utils/gq-phone'
import {
  canSubmitElectronic,
  phoneToSend,
  providerCodeToSend,
} from '@/modules/payments/utils/payment-flow'
import { toLang } from '../utils/format'

/** Shared GQ phone rule (modules/payments/utils/gq-phone), re-exported for this module. */
export { isValidGqPhone }

/** Methods a licence may be paid with, in display order (cash = counter). */
export const LICENCE_PAYMENT_METHODS = ['mobile_money', 'card', 'bank_transfer', 'cash'] as const
export type LicencePaymentMethod = (typeof LICENCE_PAYMENT_METHODS)[number]

type MethodList = CitizenPaymentMethod[] | null | undefined

/** Licence methods actually offered: those present in the API list (cash only without it). */
export function offeredLicenceMethods(methods: MethodList): LicencePaymentMethod[] {
  if (!methods) return ['cash']
  return LICENCE_PAYMENT_METHODS.filter((id) => methods.some((m) => m.code === id))
}

function methodInfo(method: string | null, methods: MethodList): CitizenPaymentMethod | null {
  return (method && methods?.find((m) => m.code === method)) || null
}

export function canSubmitMethod(
  method: string | null,
  phone: string,
  methods: MethodList,
  providerCode: string | null,
): boolean {
  if (!method || !(offeredLicenceMethods(methods) as string[]).includes(method)) return false
  const info = methodInfo(method, methods)
  // Cash without a list (options unavailable): nothing more to collect.
  if (!info) return method === 'cash'
  return canSubmitElectronic(info, providerCode, phone)
}

/** Phone / provider_code to send for the chosen method (only when required). */
export function paymentExtras(
  method: string | null,
  phone: string,
  methods: MethodList,
  providerCode: string | null,
): { phoneNumber?: string; providerCode?: string } {
  const info = methodInfo(method, methods)
  const extras: { phoneNumber?: string; providerCode?: string } = {}
  const p = phoneToSend(info, phone)
  const c = providerCodeToSend(info, providerCode)
  if (p) extras.phoneNumber = p
  if (c) extras.providerCode = c
  return extras
}

const labels = {
  title: { es: 'Método de pago', fr: 'Méthode de paiement', en: 'Payment method' },
  mobile_money: { es: 'Mobile Money', fr: 'Mobile Money', en: 'Mobile Money' },
  mobile_moneyDesc: {
    es: 'Pago con su monedero móvil',
    fr: 'Paiement avec votre portefeuille mobile',
    en: 'Payment with your mobile wallet',
  },
  card: { es: 'Tarjeta bancaria', fr: 'Carte bancaire', en: 'Bank card' },
  cardDesc: {
    es: 'Pago seguro en la página de su banco',
    fr: 'Paiement sécurisé sur la page de votre banque',
    en: 'Secure payment on your bank page',
  },
  bank_transfer: { es: 'Transferencia bancaria', fr: 'Virement bancaire', en: 'Bank transfer' },
  bank_transferDesc: {
    es: 'Pago desde su banca en línea',
    fr: 'Paiement depuis votre banque en ligne',
    en: 'Payment from your online banking',
  },
  cash: { es: 'Pago en ventanilla (efectivo)', fr: 'Paiement au guichet (espèces)', en: 'Counter payment (cash)' },
  cashDesc: {
    es: 'Presente el comprobante con QR en la ventanilla del Tesoro',
    fr: 'Présentez le justificatif avec QR au guichet du Trésor',
    en: 'Present the QR slip at the Treasury counter',
  },
} as const

const ICONS: Record<LicencePaymentMethod, typeof Smartphone> = {
  mobile_money: Smartphone,
  card: CreditCard,
  bank_transfer: Building2,
  cash: Landmark,
}

interface PaymentMethodSelectorProps {
  method: string | null
  phone: string
  /** payment_methods of the licence payment options (null: not loaded) */
  methods: MethodList
  providerCode: string | null
  onMethodChange: (method: LicencePaymentMethod) => void
  onPhoneChange: (phone: string) => void
  onProviderChange: (code: string) => void
  locale: string
  idPrefix?: string
}

export function PaymentMethodSelector({
  method, phone, methods, providerCode, onMethodChange, onPhoneChange, onProviderChange, locale, idPrefix = 'pm',
}: PaymentMethodSelectorProps) {
  const lang = toLang(locale)
  const offered = offeredLicenceMethods(methods)

  return (
    <div className="space-y-3">
      <h3 className="text-sm font-medium">{labels.title[lang]}</h3>
      <div role="radiogroup" aria-label={labels.title[lang]} className="grid gap-2 sm:grid-cols-2">
        {offered.map(id => {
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

      <WalletProviderFields
        method={methodInfo(method, methods)}
        providerCode={providerCode}
        onProviderChange={onProviderChange}
        phone={phone}
        onPhoneChange={onPhoneChange}
        idPrefix={idPrefix}
      />
    </div>
  )
}
