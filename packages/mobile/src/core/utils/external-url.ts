/**
 * Single exit point to the system browser / mail client (MobSF js_deeplink_open_url).
 *
 * `Linking.openURL` launches whatever app claims the scheme: an `intent:`,
 * `tel:`, custom-scheme or `javascript:` URL coming from an API answer (payment
 * redirect, signed download link) could start another app or a dialler.
 * Only `https:` is allowed — plus `mailto:` when the caller opts in for a
 * constant address. Anything else is refused and reported as not opened.
 */
import { Linking } from 'react-native';
import * as WebBrowser from 'expo-web-browser';

export interface OpenExternalOptions {
  /** Allow `mailto:` (constant contact addresses only). */
  allowMailto?: boolean;
}

// React Native's URL polyfill does not implement protocol/hostname getters:
// parse with anchored patterns instead. Authority without user-info ('@'),
// no whitespace / control characters anywhere.
const HTTPS_RE = /^https:\/\/[A-Za-z0-9.-]+(?::\d{1,5})?(?:[/?#][^\s]*)?$/;
const MAILTO_RE = /^mailto:[^\s@/]+@[A-Za-z0-9.-]+(?:\?[^\s]*)?$/;
const CONTROL_RE = /[\u0000-\u001f\u007f]/;

export function isSafeExternalUrl(url: unknown, options: OpenExternalOptions = {}): url is string {
  if (typeof url !== 'string' || url.length === 0 || url.length > 4096) return false;
  if (CONTROL_RE.test(url)) return false;
  if (HTTPS_RE.test(url)) return true;
  return options.allowMailto === true && MAILTO_RE.test(url);
}

/**
 * Open `url` in the in-app browser (Custom Tab / SFSafariViewController) if it
 * passes {@link isSafeExternalUrl}. Rejects (like openBrowserAsync) when the
 * browser cannot be shown; throws UnsafeUrlError for a refused URL.
 */
export class UnsafeUrlError extends Error {
  constructor() {
    super('UNSAFE_URL');
    this.name = 'UnsafeUrlError';
  }
}

export async function openInAppBrowser(url: unknown): Promise<void> {
  if (!isSafeExternalUrl(url)) throw new UnsafeUrlError();
  await WebBrowser.openBrowserAsync(url); // mobsf-ignore: js_deeplink_open_url
}

/** Open `url` if it passes {@link isSafeExternalUrl}; resolves to whether it was opened. */
export async function openExternalUrl(url: unknown, options: OpenExternalOptions = {}): Promise<boolean> {
  if (!isSafeExternalUrl(url, options)) return false;
  try {
    await Linking.openURL(url); // mobsf-ignore: js_deeplink_open_url
    return true;
  } catch {
    return false;
  }
}
