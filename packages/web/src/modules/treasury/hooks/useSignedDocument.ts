/**
 * Shared document actions of the treasury screens: open a short-lived signed
 * URL in a new tab (opener cut) and download a blob under its server name.
 */

import { useMutation } from '@tanstack/react-query';
import { saveBlob, type DownloadedFile } from '../services/download';

/**
 * Opens the tab synchronously in the click (popup blockers allow it), then
 * points it at the signed URL returned by `getUrl`; opener cut (noopener).
 */
export function useSignedUrlOpener(getUrl: (id: string) => Promise<string>, onError: (error: unknown) => void) {
  const mutation = useMutation({
    mutationFn: ({ id }: { id: string; win: Window | null }) => getUrl(id),
    onSuccess: (url, { win }) => {
      if (win) win.location.href = url;
      // Popup refused at click time: last try, never navigating away from the app.
      else window.open(url, '_blank', 'noopener,noreferrer');
    },
    onError: (error, { win }) => {
      win?.close();
      onError(error);
    },
  });
  return {
    isPending: mutation.isPending,
    mutate: (id: string) => {
      const win = window.open('', '_blank');
      if (win) win.opener = null;
      mutation.mutate({ id, win });
    },
  };
}

/** Download a document (blob) and save it; errors go to `onError`. */
export function useBlobDownload<TVars>(
  fetcher: (vars: TVars) => Promise<DownloadedFile>,
  onError: (error: unknown) => void,
) {
  return useMutation({ mutationFn: fetcher, onSuccess: saveBlob, onError });
}
