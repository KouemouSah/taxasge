/**
 * Binary documents of the treasury screens (reversement statements, deposit
 * slips…): GET as a blob with the business error code preserved, then save
 * it under the server file name.
 */

import apiClient from '@/core/api/client';

export interface DownloadedFile {
  blob: Blob;
  fileName: string;
}

/**
 * GET `url` as a blob. A blob error body hides the business code (detail):
 * it is parsed back to JSON so the error mapping still works.
 */
export async function fetchBlob(
  url: string,
  fallbackName: string,
  params?: Record<string, string>,
): Promise<DownloadedFile> {
  const response = await apiClient
    .get(url, { params, responseType: 'blob' })
    .catch(async (error: { response?: { data?: unknown } }) => {
      const data = error?.response?.data;
      if (data instanceof Blob) {
        try {
          error.response!.data = JSON.parse(await data.text());
        } catch {
          /* not JSON: keep the HTTP status fallback */
        }
      }
      throw error;
    });
  const disposition = (response.headers?.['content-disposition'] as string | undefined) || '';
  const match = disposition.match(/filename="?([^";\n]+)"?/);
  return { blob: response.data as Blob, fileName: match?.[1] || fallbackName };
}

/** Save a downloaded blob through a temporary link (object URL revoked after). */
export function saveBlob({ blob, fileName }: DownloadedFile): void {
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = fileName;
  a.rel = 'noopener noreferrer';
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
