/**
 * Bundle Workflow API Client
 * Endpoints for BUNDLE_PAYMENT workflow (citizen-facing).
 * Uses shared apiClient (Axios) with automatic token refresh + Accept-Language.
 */

import apiClient from '@/core/api/client'
import { transformKeys, toSnakeCase } from '@/core/utils/api-transform'
import { transformCitizenMethods } from '@/modules/payments/types/routing'

import type {
  BundleInitiateResponse,
  BundleValidateSelectionResponse,
  BundlePaymentResult,
  MyCompaniesResponse,
  SearchCompanyResponse,
  ClassifyPreviewResponse,
  InstallmentPlan,
  LicencePaymentOptions,
} from '../types'
import type { ProcessingMode } from '@/types/service-bundle'

const BASE = '/bundle-workflow'

async function get<T>(path: string, params?: Record<string, unknown>): Promise<T> {
  const searchParams = new URLSearchParams()
  if (params) {
    for (const [k, v] of Object.entries(params)) {
      if (v !== undefined && v !== null) searchParams.set(k, String(v))
    }
  }
  const query = searchParams.toString()
  const url = query ? `${BASE}${path}?${query}` : `${BASE}${path}`
  const { data } = await apiClient.get(url)
  return transformKeys<T>(data)
}

async function post<T>(path: string, body?: unknown): Promise<T> {
  const { data } = await apiClient.post(
    `${BASE}${path}`,
    body ? toSnakeCase(body) : undefined,
  )
  return transformKeys<T>(data)
}

// ========== Bundle Workflow API ==========

export const bundleWorkflowApi = {
  /**
   * Get user's companies with pending obligation counts (max 5).
   * Sorted by urgency (pending obligations first).
   */
  getMyCompanies: (fiscalYear?: number): Promise<MyCompaniesResponse> =>
    get('/my-companies', { fiscal_year: fiscalYear }),

  /**
   * Search companies eligible for bundle payment.
   * Filters: regimen_fiscal='bundle', is_active=true.
   */
  searchCompany: (q: string, limit: number = 10): Promise<SearchCompanyResponse> =>
    get('/search-company', { q, limit }),

  /**
   * Verify company, find/create license, return obligations for review.
   * Main entry point after company identification.
   */
  initiate: (companyId: string, fiscalYear?: number): Promise<BundleInitiateResponse> =>
    post('/initiate', { companyId, fiscalYear }),

  /**
   * Preview classification WITHOUT creating company/license.
   * Returns extracted data, resolved zone, classification, available options.
   */
  classifyPreview: (
    extraction: Record<string, unknown>,
    zoneId?: string,
  ): Promise<ClassifyPreviewResponse> =>
    post('/classify-preview', { extraction, zone_id: zoneId || undefined }),

  /**
   * Create company from OCR extraction, classify, then initiate workflow.
   * Accepts optional zone_id/commerce_type overrides if auto-resolution failed.
   */
  initiateFromUpload: (
    extraction: Record<string, unknown>,
    fiscalYear?: number,
    zoneId?: string,
    commerceType?: string,
  ): Promise<BundleInitiateResponse> =>
    post('/initiate-from-upload', { extraction, fiscalYear, zoneId, commerceType }),

  /**
   * Validate mode + obligation selection before payment.
   */
  validateSelection: (
    licenseId: string,
    processingMode: string,
    selectedObligationIds?: string[],
  ): Promise<BundleValidateSelectionResponse> =>
    post('/validate-selection', {
      licenseId,
      processingMode,
      selectedObligationIds,
    }),

  /**
   * Create service_request + service_payment + link obligations (atomic).
   * Electronic methods (F6b): actionType redirect (redirectUrl),
   * wait_confirmation or payer_instructions (instructions, no redirect).
   * Cash: payment reference for agent validation.
   * providerCode: only when the payer chose among several wallets.
   */
  initiatePayment: (params: {
    licenseId: string
    processingMode: string
    paymentMethod: string
    selectedObligationIds: string[]
    phoneNumber?: string
    providerCode?: string
    wizardSessionId?: string
  }): Promise<BundlePaymentResult> =>
    post('/initiate-payment', params),

  // ========== Licence payment options & instalment plans (L3) ==========

  /** Remaining due per obligation, collector, instalment eligibility, active plan. */
  getPaymentOptions: async (licenseId: string): Promise<LicencePaymentOptions> => {
    const { data } = await apiClient.get(`/licenses/${licenseId}/payment-options`)
    const options = transformKeys<LicencePaymentOptions>(data)
    // Routed methods through the shared strict transform (same as batch /
    // service requests); absent list stays undefined → counter (cash) only.
    const raw = (data as { payment_methods?: unknown } | null)?.payment_methods
    options.paymentMethods = Array.isArray(raw) ? transformCitizenMethods(raw) : undefined
    return options
  },

  /** Option 1 — schedule pro-rata over the chosen obligations (2..12 tranches). */
  createPaymentPlan: async (
    licenseId: string,
    params: { installmentsCount: number; processingMode: ProcessingMode; obligationIds?: string[] },
  ): Promise<InstallmentPlan> => {
    const { data } = await apiClient.post(
      `/licenses/${licenseId}/payment-plans`,
      toSnakeCase(params),
    )
    return transformKeys<InstallmentPlan>(data)
  },

  getActivePaymentPlan: async (licenseId: string): Promise<InstallmentPlan | null> => {
    const { data } = await apiClient.get(`/licenses/${licenseId}/payment-plans/active`)
    return transformKeys<{ plan: InstallmentPlan | null }>(data).plan
  },

  /** Pay ONE tranche — same response shape as initiatePayment. */
  payInstallment: async (
    licenseId: string,
    planId: string,
    seq: number,
    params: { paymentMethod: string; phoneNumber?: string; providerCode?: string },
  ): Promise<BundlePaymentResult> => {
    const { data } = await apiClient.post(
      `/licenses/${licenseId}/payment-plans/${planId}/installments/${seq}/pay`,
      toSnakeCase(params),
    )
    return transformKeys<BundlePaymentResult>(data)
  },

  /** Citizen: only before the first paid tranche (409 PLAN_ALREADY_STARTED otherwise). */
  cancelPaymentPlan: async (
    licenseId: string,
    planId: string,
    reason?: string,
  ): Promise<InstallmentPlan> => {
    const q = reason ? `?reason=${encodeURIComponent(reason)}` : ''
    const { data } = await apiClient.delete(`/licenses/${licenseId}/payment-plans/${planId}${q}`)
    return transformKeys<{ plan: InstallmentPlan }>(data).plan
  },

  // ========== Citizen Company Management ==========

  /** Company detail with license + obligations + inspections */
  getMyCompanyDetail: (companyId: string, fiscalYear?: number) =>
    get<CompanyDetailResponse>(`/my-companies/${companyId}`, { fiscal_year: fiscalYear }),

  /** Payment history for a company (paginated) */
  getMyCompanyPayments: (companyId: string, page = 1, pageSize = 20) =>
    get<CompanyPaymentsResponse>(`/my-companies/${companyId}/payments`, { page, page_size: pageSize }),

  /** Download license PDF for citizen's own company */
  downloadLicensePdf: async (companyId: string, language = 'es'): Promise<void> => {
    const { data } = await apiClient.get(
      `${BASE}/my-companies/${companyId}/license-pdf?language=${language}`,
      { responseType: 'blob' },
    )
    const blob = new Blob([data], { type: 'application/pdf' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `license-${companyId}.pdf`
    a.click()
    URL.revokeObjectURL(url)
  },

  /** Payment attestation PDF — 409 LICENSE_NOT_PAID until every obligation is paid. */
  downloadPaymentAttestation: async (companyId: string, language = 'es'): Promise<void> => {
    const { data } = await apiClient.get(
      `${BASE}/my-companies/${companyId}/payment-attestation?language=${language}`,
      { responseType: 'blob' },
    )
    const blob = new Blob([data], { type: 'application/pdf' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `attestation-${companyId}.pdf`
    a.click()
    URL.revokeObjectURL(url)
  },
}

// ========== Citizen Company Types ==========

export interface CompanyDetailResponse {
  company: {
    id: string; legalName: string; nif: string | null; registrationNumber: string | null
    regimenFiscal: string | null; commerceType: string | null; objetoSocial: string | null
    formaJuridica: string | null; isActive: boolean; isVerified: boolean
    zoneCode: string | null; cityName: string | null
  }
  license: {
    id: string; status: string; fiscalYear: number; totalAmount: number
    amountPaid: number; amountRemaining: number; penaltyAmount: number
    obligationsTotal: number; obligationsPaid: number
    deadline: string | null; completedAt: string | null; expiryDate: string
    certificateNumber: string | null; certificateUrl: string | null
    /** Payment attestation (all obligations paid) — NOT the licence itself. */
    attestationNumber: string | null; attestationAvailable: boolean
  } | null
  obligations: Array<{
    id: string; feeType: string; amount: number; penaltyAmount: number
    status: string; dueDate: string | null; paidAt: string | null
    serviceName: string | null; serviceCode: string | null; ministryName: string | null
  }>
  inspections: Array<{
    id: string; date: string | null; status: string; result: string | null
    conforme: boolean | null; activityDeclared: string | null; activityObserved: string | null
    miseEnDemeure: boolean; miseEnDemeureDeadline: string | null
    sealApplied: boolean; sealReason: string | null; sealApprovedAt: string | null
    paymentCollected: boolean; paymentReceipt: string | null; paymentAmount: number | null
    notes: string | null; createdAt: string | null
  }>
  fiscalYear: number
}

export interface CompanyPaymentsResponse {
  payments: Array<{
    id: string; reference: string; srReference: string | null
    amount: number; currency: string; method: string; status: string
    feeType: string | null; entityCode: string | null
    receiptNumber: string | null; receiptUrl: string | null
    createdAt: string | null; validatedAt: string | null
  }>
  total: number; page: number; pageSize: number
}
