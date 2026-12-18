/**
 * Bundle license PDF download — fetch the streamed PDF from
 * `GET /bundle-workflow/my-companies/{id}/license-pdf` and open it via
 * the native share/preview UI.
 *
 * Different pattern from the vault download flow:
 *   - vault returns a Firebase signed URL (cached + opened directly).
 *   - bundle license is streamed from the backend, requiring our JWT.
 * We persist to the cache directory and hand off to `expo-sharing`.
 */

import * as FileSystem from 'expo-file-system/legacy';
import * as Sharing from 'expo-sharing';

import { appConfig } from '@core/config/app';
import { getAccessToken } from '@core/auth/auth-storage';

export async function downloadLicensePdf(
  companyId: string,
  language: 'es' | 'fr' | 'en' = 'es',
): Promise<void> {
  return downloadCompanyPdf(companyId, 'license-pdf', 'license', language, 'License PDF');
}

/**
 * Payment attestation (`/payment-attestation`) — proves the licence is fully
 * paid; NOT the licence itself (issued once every ministry has processed its
 * part). The backend answers 409 until every obligation is paid.
 */
export async function downloadPaymentAttestation(
  companyId: string,
  language: 'es' | 'fr' | 'en' = 'es',
): Promise<void> {
  return downloadCompanyPdf(
    companyId, 'payment-attestation', 'attestation', language, 'Payment attestation',
  );
}

async function downloadCompanyPdf(
  companyId: string,
  endpoint: 'license-pdf' | 'payment-attestation',
  prefix: string,
  language: 'es' | 'fr' | 'en',
  dialogTitle: string,
): Promise<void> {
  return downloadAuthedPdf(
    `/bundle-workflow/my-companies/${encodeURIComponent(companyId)}/${endpoint}?language=${encodeURIComponent(language)}`,
    `${prefix}-${companyId}-${language}.pdf`,
    dialogTitle,
  );
}

/**
 * Manual payment slip (cash/check awaiting the counter agent) —
 * `GET /payments/{id}/slip`, payer only, 409 once the payment is validated
 * (the receipt replaces it).
 */
export async function downloadPaymentSlip(paymentId: string, reference?: string | null): Promise<void> {
  const safeName = (reference || paymentId).replace(/[^A-Za-z0-9_-]/g, '_');
  return downloadAuthedPdf(
    `/payments/${encodeURIComponent(paymentId)}/slip`,
    `slip-${safeName}.pdf`,
    'Payment slip',
  );
}

/** Stream an authenticated PDF (path relative to /api/v1) to the cache, then share it. */
async function downloadAuthedPdf(path: string, fileName: string, dialogTitle: string): Promise<void> {
  const token = await getAccessToken();
  if (!token) {
    throw new Error('Not authenticated');
  }
  const url = `${appConfig.api.baseUrl}/api/v1${path}`;
  const target = `${FileSystem.cacheDirectory ?? ''}${fileName}`;

  const result = await FileSystem.downloadAsync(url, target, {
    headers: { Authorization: `Bearer ${token}` },
  });
  if (result.status !== 200) {
    throw new Error(`Download failed (HTTP ${result.status})`);
  }

  const canShare = await Sharing.isAvailableAsync();
  if (!canShare) {
    throw new Error('Sharing not available on this device');
  }
  await Sharing.shareAsync(result.uri, {
    mimeType: 'application/pdf',
    UTI: 'com.adobe.pdf',
    dialogTitle,
  });
}
