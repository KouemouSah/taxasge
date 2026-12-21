/**
 * Bundle Workflow Types
 * Matches backend response shapes from BundleWorkflowService + BundleWorkflowRoutes.
 * All types use camelCase (transformed from backend snake_case via transformKeys).
 */

import type { FeeType, ProcessingMode } from '@/types/service-bundle'
import type { LicenseStatus, ObligationStatus } from '@/types/commercial-license'
import type { CitizenPaymentMethod, PaymentInstructions } from '@/modules/payments/types/routing'

// ── Wizard Steps ────────────────────────────────────────────────

export enum BundleStep {
  COMPANY_IDENTIFICATION = 0,
  DOCUMENT_UPLOAD = 1,
  CLASSIFICATION = 2,
  OBLIGATIONS_REVIEW = 3,
  PAYMENT = 4,
  CONFIRMATION = 5,
}

export const BUNDLE_STEP_LABELS: Record<BundleStep, { es: string; fr: string; en: string }> = {
  [BundleStep.COMPANY_IDENTIFICATION]: {
    es: 'Empresa',
    fr: 'Entreprise',
    en: 'Company',
  },
  [BundleStep.DOCUMENT_UPLOAD]: {
    es: 'Documentos',
    fr: 'Documents',
    en: 'Documents',
  },
  [BundleStep.CLASSIFICATION]: {
    es: 'Zona y Categoria',
    fr: 'Zone et Categorie',
    en: 'Zone & Category',
  },
  [BundleStep.OBLIGATIONS_REVIEW]: {
    es: 'Obligaciones',
    fr: 'Obligations',
    en: 'Obligations',
  },
  [BundleStep.PAYMENT]: {
    es: 'Pago',
    fr: 'Paiement',
    en: 'Payment',
  },
  [BundleStep.CONFIRMATION]: {
    es: 'Confirmacion',
    fr: 'Confirmation',
    en: 'Confirmation',
  },
}

// ── Company Types ───────────────────────────────────────────────

export interface CompanySummary {
  id: string
  legalName: string
  taxId: string
  nif: string | null
  registrationNumber: string | null
  commerceType: string | null
  regimenFiscal: string | null
  zoneCode: string | null
  cityName: string | null
  isVerified: boolean
}

export interface CompanySearchResult extends CompanySummary {
  registeredByCurrentUser: boolean
}

export interface MyCompanyWithStatus {
  company: CompanySummary
  licenseId: string | null
  licenseStatus: LicenseStatus | null
  pendingObligations: number
  fiscalYear: number
  isEligible: boolean
}

// ── Bundle / License Types ──────────────────────────────────────

export interface BundleSummary {
  id: string
  commerceType: string
  nameEs: string
}

export interface ObligationItem {
  id: string
  bundleItemId: string
  fiscalServiceName: string
  feeType: FeeType
  ministryName: string
  amount: number
  penaltyAmount: number
  total: number
  status: ObligationStatus
  isPayable: boolean
  dueDate: string | null
  paidAt: string | null
}

// ── Classification Preview Types ─────────────────────────────────

export interface ClassifyPreviewResponse {
  extractedData: {
    legalName: string | null
    registrationNumber: string | null
    nif: string | null
    formaJuridica: string | null
    localidad: string | null
    provincia: string | null
    sector: string | null
    objetoSocial: string | null
  }
  zoneResolved: boolean
  zone: { id: string; code: string; name: string; tier?: string } | null
  detectedTier: string | null
  detectedCity: string | null
  tierZones: Array<{ id: string; code: string; tier: string; rank: number; name: string; description: string }>
  availableZones: Array<{ id: string; code: string; tier: string; rank: number; name: string; description: string }>
  classification: {
    regimenFiscal: string | null
    commerceType: string | null
    confidence: number
  }
  availableCategories: Array<{ commerceType: string; bundleName: string }>
  availableCommerceTypes: Array<{ commerceType: string; bundleName: string }>
  needsManualZone: boolean
  needsManualCategory: boolean
}

// ── Request Types ───────────────────────────────────────────────

export interface BundleInitiateRequest {
  companyId: string
  fiscalYear?: number
}

export interface BundleInitiateFromUploadRequest {
  extraction: Record<string, unknown>
  fiscalYear?: number
  zoneId?: string
  commerceType?: string
}

export interface BundleValidateSelectionRequest {
  licenseId: string
  processingMode: ProcessingMode
  selectedObligationIds?: string[]
}

export interface BundleInitiatePaymentRequest {
  licenseId: string
  processingMode: ProcessingMode
  paymentMethod: string
  selectedObligationIds: string[]
  phoneNumber?: string
  wizardSessionId?: string
}

// ── Response Types ──────────────────────────────────────────────

export interface BundleInitiateResponse {
  licenseId: string
  alreadyComplete: boolean
  licenseStatus: LicenseStatus
  totalAmount: number
  amountPaid: number
  amountRemaining: number
  obligations: ObligationItem[]
  company: CompanySummary
  bundle: BundleSummary
  fiscalYear: number
  currency: string
  processingModesAvailable: ProcessingMode[]
  /** Mode chosen at the year's first payment — the other one is refused (409). */
  processingModeLocked?: ProcessingMode | null
  companyCreated?: boolean
  companyAlreadyExisted?: boolean
}

export interface BundleValidateSelectionResponse {
  valid: boolean
  processingMode: ProcessingMode
  selectedCount: number
  totalAmount: number
  selectedObligationIds: string[]
  currency: string
}

export interface BundlePaymentResult {
  success: boolean
  serviceRequestId: string
  paymentId: string
  paymentReference: string
  /** 'redirect' flow only (bank checkout page) */
  redirectUrl: string | null
  requiresAction: boolean
  /** redirect | wait_confirmation | payer_instructions | agent_validation_* (F6b) */
  actionType: string | null
  /** Deadline of a phone approval request (wait_confirmation) */
  expiresAt?: string | null
  /** Next step when there is no checkout page (phone approval / merchant code) */
  instructions?: PaymentInstructions | null
  totalAmount: number
  obligationsCount: number
  processingMode: ProcessingMode
  /** Single collector (guichet unique) — TESORO by default */
  collectorEntityCode?: string
  /** Allocation of the single payment per beneficiary entity */
  beneficiaries?: BeneficiarySubtotal[]
  /** Cash/check only: payable slip (QR) to present at the counter */
  slipUrl?: string | null
  /** Set when the payment settles one tranche of an instalment plan */
  installmentPlanId?: string
  installmentSeq?: number
  messageEs: string
  messageFr: string
  messageEn: string
}

export interface MyCompaniesResponse {
  companies: MyCompanyWithStatus[]
}

export interface SearchCompanyResponse {
  companies: CompanySearchResult[]
  total: number
}

// ── Licence payment options & instalment plans (phase L3/L4) ───
// Backend: GET /licenses/{id}/payment-options, /payment-plans/*

export type InstallmentFrequency = 'weekly' | 'biweekly' | 'monthly' | 'quarterly'
export type InstallmentPlanStatus = 'active' | 'completed' | 'defaulted' | 'cancelled'
export type InstallmentStatus = 'pending' | 'payment_pending' | 'paid' | 'overdue' | 'cancelled'

export interface PayableObligation {
  id: string
  feeType: FeeType
  /** Entity receiving the money after allocation (TESORO, AYUNTAMIENTO, CAMARA...) */
  beneficiaryEntityCode: string
  serviceName: string | null
  serviceCode: string | null
  amount: number
  penaltyAmount: number
  amountPaid: number
  /** amount + penalty - amountPaid: what is actually charged */
  remaining: number
  status: ObligationStatus
  dueDate: string | null
}

export interface InstallmentPreview {
  installmentsCount: number
  installments: Array<{ seq: number; dueDate: string; amount: number }>
}

export interface InstallmentOptions {
  eligible: boolean
  /** Backend refusal code when not eligible (INSTALLMENT_WINDOW_EXCEEDED...) */
  reason: string | null
  frequency: InstallmentFrequency
  deadline: string | null
  bundleMaxInstallments: number
  maxInstallments: number
  allowedCounts: number[]
  previews: InstallmentPreview[]
  /** Anonymous catalogue preview only — never gates the citizen journey. */
  publicVisible: boolean
}

export interface InstallmentItem {
  seq: number
  dueDate: string
  amount: number
  status: InstallmentStatus
  paymentId: string | null
  paymentReference: string | null
  paidAt: string | null
  /** Only the next unpaid tranche is payable (tranches are paid in order). */
  payable: boolean
}

export interface InstallmentPlan {
  id: string
  licenseId: string
  status: InstallmentPlanStatus
  installmentsCount: number
  frequency: InstallmentFrequency
  processingMode: ProcessingMode
  totalAmount: number
  amountPaid: number
  remaining: number
  obligationIds: string[]
  firstDueDate: string
  lastDueDate: string
  createdAt: string | null
  cancelledAt: string | null
  defaultedAt: string | null
  completedAt: string | null
  nextInstallmentSeq: number | null
  installments: InstallmentItem[]
}

export interface LicencePaymentOptions {
  licenseId: string
  fiscalYear: number
  licenseStatus: LicenseStatus
  collectorEntityCode: string
  processingMode: ProcessingMode | null
  processingModeLocked: ProcessingMode | null
  payableObligations: PayableObligation[]
  totalRemaining: number
  obligationsInPayment: number
  installments: InstallmentOptions
  activePlan: InstallmentPlan | null
  /** Methods the citizen may use here, with the wallets serving each (F6b) */
  paymentMethods?: CitizenPaymentMethod[]
}

export interface BeneficiarySubtotal {
  entityCode: string
  subtotal: number
  count: number
}
