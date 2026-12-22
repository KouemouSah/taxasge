/**
 * Biometric quick login storage (MobSF fix, backend migration 365).
 *
 * Guarantees under test:
 * - no password is ever written: only a device secret (biometric-gated) and
 *   non-secret metadata (e-mail + credential id);
 * - the secret is written and read with requireAuthentication, device-only;
 * - legacy plaintext-password entries are purged (startup + clear);
 * - a cancelled prompt keeps the credential, an invalidated keystore key or a
 *   missing secret wipes it;
 * - malformed metadata is treated as "not enabled".
 */

import * as SecureStore from 'expo-secure-store';
import {
  clearBiometricCredentials,
  getBiometricDeviceToken,
  getBiometricMeta,
  hasBiometricCredentials,
  purgeLegacyPasswordCredentials,
  saveBiometricDeviceCredential,
} from '@core/security/biometric-login';

const mockStore = new Map<string, string>();
const mockSetOpts = new Map<string, unknown>();
const mockGetImpl: { fn: ((k: string) => Promise<string | null>) | null } = { fn: null };

jest.mock('expo-secure-store', () => ({
  AFTER_FIRST_UNLOCK: 'AFTER_FIRST_UNLOCK',
  WHEN_UNLOCKED_THIS_DEVICE_ONLY: 'WHEN_UNLOCKED_THIS_DEVICE_ONLY',
  getItemAsync: jest.fn(async (k: string, opts?: unknown) => {
    mockSetOpts.set(`get:${k}`, opts);
    if (mockGetImpl.fn) return mockGetImpl.fn(k);
    return mockStore.get(k) ?? null;
  }),
  setItemAsync: jest.fn(async (k: string, v: string, opts?: unknown) => {
    mockStore.set(k, v);
    mockSetOpts.set(k, opts);
  }),
  deleteItemAsync: jest.fn(async (k: string) => {
    mockStore.delete(k);
  }),
}));
jest.mock('expo-local-authentication', () => ({
  hasHardwareAsync: jest.fn(async () => true),
  isEnrolledAsync: jest.fn(async () => true),
}));

const TOKEN = 'A'.repeat(43);
const PROMPT = 'Verify';

beforeEach(() => {
  mockStore.clear();
  mockSetOpts.clear();
  mockGetImpl.fn = null;
  jest.clearAllMocks();
});

describe('saveBiometricDeviceCredential', () => {
  it('stores the device secret behind the biometric gate and never a password', async () => {
    await saveBiometricDeviceCredential('ana@example.org', 'cred-1', TOKEN, PROMPT);

    expect(mockStore.get('biometric_device_token')).toBe(TOKEN);
    expect(mockSetOpts.get('biometric_device_token')).toEqual({
      keychainAccessible: 'WHEN_UNLOCKED_THIS_DEVICE_ONLY',
      requireAuthentication: true,
      authenticationPrompt: PROMPT,
    });
    expect(JSON.parse(mockStore.get('biometric_device_meta') ?? '{}')).toEqual({
      email: 'ana@example.org',
      credentialId: 'cred-1',
    });
    // Metadata is not secret: readable without a prompt.
    expect(mockSetOpts.get('biometric_device_meta')).toEqual({ keychainAccessible: 'AFTER_FIRST_UNLOCK' });
    expect([...mockStore.keys()].some((k) => k.includes('pass'))).toBe(false);
  });
});

describe('getBiometricDeviceToken', () => {
  it('returns the secret, read with requireAuthentication', async () => {
    await saveBiometricDeviceCredential('ana@example.org', 'cred-1', TOKEN, PROMPT);
    const out = await getBiometricDeviceToken(PROMPT);
    expect(out).toEqual({
      status: 'ok',
      deviceToken: TOKEN,
      meta: { email: 'ana@example.org', credentialId: 'cred-1' },
    });
    expect(mockSetOpts.get('get:biometric_device_token')).toMatchObject({ requireAuthentication: true });
  });

  it('is unavailable without metadata and never prompts', async () => {
    expect(await getBiometricDeviceToken(PROMPT)).toEqual({ status: 'unavailable' });
    expect(SecureStore.getItemAsync).not.toHaveBeenCalledWith('biometric_device_token', expect.anything());
  });

  it('keeps the credential when the user cancels the prompt', async () => {
    await saveBiometricDeviceCredential('ana@example.org', 'cred-1', TOKEN, PROMPT);
    mockGetImpl.fn = async (k) => {
      if (k === 'biometric_device_token') throw new Error('User canceled the authentication');
      return mockStore.get(k) ?? null;
    };
    expect(await getBiometricDeviceToken(PROMPT)).toEqual({ status: 'cancelled' });
    expect(mockStore.has('biometric_device_token')).toBe(true);
  });

  it('wipes the credential when the keystore key was invalidated', async () => {
    await saveBiometricDeviceCredential('ana@example.org', 'cred-1', TOKEN, PROMPT);
    mockGetImpl.fn = async (k) => {
      if (k === 'biometric_device_token') throw new Error('Key permanently invalidated');
      return mockStore.get(k) ?? null;
    };
    expect(await getBiometricDeviceToken(PROMPT)).toEqual({ status: 'unavailable' });
    expect(mockStore.size).toBe(0);
  });

  it('wipes dangling metadata when the secret is missing', async () => {
    mockStore.set('biometric_device_meta', JSON.stringify({ email: 'a@b.c', credentialId: 'x' }));
    expect(await getBiometricDeviceToken(PROMPT)).toEqual({ status: 'unavailable' });
    expect(mockStore.has('biometric_device_meta')).toBe(false);
  });
});

describe('metadata', () => {
  it.each([
    ['not json', '{oops'],
    ['missing id', JSON.stringify({ email: 'a@b.c' })],
    ['wrong types', JSON.stringify({ email: 1, credentialId: 2 })],
  ])('treats %s as not enabled', async (_label, raw) => {
    mockStore.set('biometric_device_meta', raw);
    expect(await getBiometricMeta()).toBeNull();
    expect(await hasBiometricCredentials()).toBe(false);
  });
});

describe('legacy plaintext password entries', () => {
  it('are purged at startup', async () => {
    mockStore.set('biometric_login_email', 'ana@example.org');
    mockStore.set('biometric_login_pass', 'Old-Passw0rd!');
    await purgeLegacyPasswordCredentials();
    expect(mockStore.has('biometric_login_pass')).toBe(false);
    expect(mockStore.has('biometric_login_email')).toBe(false);
  });

  it('are purged with the current entries on clear', async () => {
    mockStore.set('biometric_login_pass', 'Old-Passw0rd!');
    await saveBiometricDeviceCredential('ana@example.org', 'cred-1', TOKEN, PROMPT);
    await clearBiometricCredentials();
    expect(mockStore.size).toBe(0);
  });
});
