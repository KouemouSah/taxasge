/**
 * External URL gate (MobSF js_deeplink_open_url): only https (and mailto on
 * opt-in) ever reaches Linking.openURL.
 */
import { Linking } from 'react-native';
import * as WebBrowser from 'expo-web-browser';

import {
  isSafeExternalUrl,
  openExternalUrl,
  openInAppBrowser,
  UnsafeUrlError,
} from '@core/utils/external-url';

jest.mock('expo-web-browser', () => ({ openBrowserAsync: jest.fn(async () => ({ type: 'opened' })) }));

describe('isSafeExternalUrl', () => {
  it.each([
    'https://pay.example/checkout?id=1',
    'https://taxasge.emacsah.com/documents/formulaires/IMPRESO-COMUN.pdf',
    'https://storage.example:8443/a/b#frag',
    'https://example.org',
  ])('accepts %s', (url) => {
    expect(isSafeExternalUrl(url)).toBe(true);
  });

  it.each([
    ['http (cleartext)', 'http://pay.example/x'],
    ['javascript', 'javascript:alert(1)'],
    ['intent', 'intent://scan/#Intent;scheme=zxing;end'],
    ['tel', 'tel:+240000000'],
    ['custom scheme', 'facil://payment/result'],
    ['user-info spoofing', 'https://pay.example@evil.example/x'],
    ['whitespace', 'https://pay.example/ x'],
    ['control char', 'https://pay.example/\u0000x'],
    ['newline', 'https://pay.example/\nx'],
    ['empty', ''],
    ['not a string', 42],
    ['too long', `https://a.example/${'x'.repeat(5000)}`],
    ['mailto without opt-in', 'mailto:a@b.example'],
  ])('refuses %s', (_label, url) => {
    expect(isSafeExternalUrl(url)).toBe(false);
  });

  it('accepts mailto only on opt-in', () => {
    expect(isSafeExternalUrl('mailto:a@b.example?subject=Hi', { allowMailto: true })).toBe(true);
    expect(isSafeExternalUrl('mailto:a@b.example\nbcc:x@y.z', { allowMailto: true })).toBe(false);
  });
});

describe('openExternalUrl', () => {
  beforeEach(() => {
    jest.restoreAllMocks();
  });

  it('opens a safe URL', async () => {
    const spy = jest.spyOn(Linking, 'openURL').mockResolvedValue(true);
    await expect(openExternalUrl('https://pay.example/x')).resolves.toBe(true);
    expect(spy).toHaveBeenCalledWith('https://pay.example/x');
  });

  it('never calls Linking for an unsafe URL', async () => {
    const spy = jest.spyOn(Linking, 'openURL').mockResolvedValue(true);
    await expect(openExternalUrl('intent://x#Intent;end')).resolves.toBe(false);
    expect(spy).not.toHaveBeenCalled();
  });

  it('reports a failure of the system handler', async () => {
    jest.spyOn(Linking, 'openURL').mockRejectedValue(new Error('no handler'));
    await expect(openExternalUrl('https://pay.example/x')).resolves.toBe(false);
  });
});

describe('openInAppBrowser', () => {
  it('opens a safe URL in the in-app browser', async () => {
    await openInAppBrowser('https://pay.example/checkout');
    expect(WebBrowser.openBrowserAsync).toHaveBeenCalledWith('https://pay.example/checkout');
  });

  it('refuses an unsafe URL without opening anything', async () => {
    (WebBrowser.openBrowserAsync as jest.Mock).mockClear();
    await expect(openInAppBrowser('intent://x#Intent;end')).rejects.toBeInstanceOf(UnsafeUrlError);
    expect(WebBrowser.openBrowserAsync).not.toHaveBeenCalled();
  });
});
