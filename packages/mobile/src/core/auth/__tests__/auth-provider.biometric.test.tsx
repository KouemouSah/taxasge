/**
 * Biometric quick login — mobile AuthProvider (MobSF fix, backend migration 365).
 *
 * Security invariants pinned here:
 * - biometric login sends the device credential, never an e-mail/password;
 * - 2FA still applies; a 401 (revoked / expired / password changed) wipes the
 *   local credential, a network error keeps it;
 * - enabling sends the password to the backend only and stores what the
 *   backend returns (never the password); the previous credential is revoked;
 * - disabling and signing out revoke the credential server side first;
 * - a session expiry no longer wipes the credential; legacy password entries
 *   are purged at every start.
 */
import React from 'react';
import { act, renderHook } from '@testing-library/react-native';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';

import { AuthProvider } from '@core/auth/auth-provider';
import { useAuth } from '@core/hooks/use-auth';
import { API_ENDPOINTS } from '@core/api/endpoints';
import apiClient from '@core/api/client';
import { getAccessToken, getUserProfile, setTokens } from '@core/auth/auth-storage';
import {
  clearBiometricCredentials,
  getBiometricDeviceToken,
  getBiometricMeta,
  purgeLegacyPasswordCredentials,
  saveBiometricDeviceCredential,
} from '@core/security/biometric-login';

jest.mock('@core/api/client', () => ({
  __esModule: true,
  default: { get: jest.fn(), post: jest.fn(), delete: jest.fn() },
}));
jest.mock('@core/auth/auth-storage', () => ({
  clearAllAuthData: jest.fn(async () => undefined),
  getAccessToken: jest.fn(async () => null),
  getRefreshToken: jest.fn(async () => 'refresh-0'),
  getUserProfile: jest.fn(() => null),
  setTokens: jest.fn(async () => undefined),
  setUserProfile: jest.fn(),
}));
jest.mock('@core/security/biometric-login', () => ({
  clearBiometricCredentials: jest.fn(async () => undefined),
  purgeLegacyPasswordCredentials: jest.fn(async () => undefined),
  getBiometricMeta: jest.fn(async () => null),
  getBiometricDeviceToken: jest.fn(async () => ({ status: 'unavailable' })),
  saveBiometricDeviceCredential: jest.fn(async () => undefined),
}));
jest.mock('expo-device', () => ({ modelName: 'Test Phone' }));
jest.mock('@core/observability/sentry', () => ({ setSentryUser: jest.fn() }));
jest.mock('@core/observability/logrocket', () => ({ identifyLogRocket: jest.fn() }));
jest.mock('@core/security/device-integrity', () => ({
  reportDeviceIntegrity: jest.fn(async () => undefined),
}));

const client = apiClient as unknown as { get: jest.Mock; post: jest.Mock; delete: jest.Mock };
const PROFILE = { id: 'u-1', email: 'user@example.org', role: 'citizen', preferred_language: 'es' };
const TOKENS = {
  access_token: 'access-1',
  refresh_token: 'refresh-1',
  token_type: 'bearer',
  expires_in: 1800,
  user: PROFILE,
};
const DEVICE_TOKEN = 'D'.repeat(43);
const META = { email: 'user@example.org', credentialId: 'cred-old' };
const PROMPT = 'Verify';

function axiosError(status?: number) {
  return Object.assign(new Error('request failed'), {
    isAxiosError: true,
    response: status ? { status } : undefined,
  });
}

function setup() {
  const queryClient = new QueryClient();
  const wrapper = ({ children }: { children: React.ReactNode }) => (
    <QueryClientProvider client={queryClient}>
      <AuthProvider>{children}</AuthProvider>
    </QueryClientProvider>
  );
  return renderHook(() => useAuth(), { wrapper });
}

async function settle(): Promise<void> {
  await act(async () => undefined);
}

beforeEach(() => {
  jest.clearAllMocks();
  client.get.mockResolvedValue({ data: PROFILE });
  client.delete.mockResolvedValue({ data: { revoked: true } });
  (getAccessToken as jest.Mock).mockResolvedValue(null);
  (getUserProfile as jest.Mock).mockReturnValue(null);
  (getBiometricMeta as jest.Mock).mockResolvedValue(null);
  (getBiometricDeviceToken as jest.Mock).mockResolvedValue({ status: 'unavailable' });
});

describe('signInWithBiometric', () => {
  it('exchanges the device credential (never a password) for a session', async () => {
    (getBiometricDeviceToken as jest.Mock).mockResolvedValue({ status: 'ok', deviceToken: DEVICE_TOKEN, meta: META });
    client.post.mockResolvedValueOnce({ data: TOKENS });
    const { result } = setup();
    await settle();

    let outcome: unknown;
    await act(async () => {
      outcome = await result.current.signInWithBiometric(PROMPT);
    });

    expect(getBiometricDeviceToken).toHaveBeenCalledWith(PROMPT);
    expect(client.post).toHaveBeenCalledTimes(1);
    expect(client.post).toHaveBeenCalledWith(API_ENDPOINTS.auth.deviceLogin, { device_token: DEVICE_TOKEN });
    expect(outcome).toEqual({ type: 'success' });
    expect(setTokens).toHaveBeenCalledWith('access-1', 'refresh-1');
    expect(result.current.isAuthenticated).toBe(true);
  });

  it('still requires the second factor', async () => {
    (getBiometricDeviceToken as jest.Mock).mockResolvedValue({ status: 'ok', deviceToken: DEVICE_TOKEN, meta: META });
    client.post.mockResolvedValueOnce({ data: { requires_2fa: true, temp_token: 'tmp', message: 'm' } });
    const { result } = setup();
    await settle();

    let outcome: unknown;
    await act(async () => {
      outcome = await result.current.signInWithBiometric(PROMPT);
    });
    expect(outcome).toEqual({ type: 'requires_2fa', tempToken: 'tmp' });
    expect(setTokens).not.toHaveBeenCalled();
  });

  it('forgets a credential the server refuses (401)', async () => {
    (getBiometricDeviceToken as jest.Mock).mockResolvedValue({ status: 'ok', deviceToken: DEVICE_TOKEN, meta: META });
    client.post.mockRejectedValueOnce(axiosError(401));
    const { result } = setup();
    await settle();

    let outcome: unknown;
    await act(async () => {
      outcome = await result.current.signInWithBiometric(PROMPT);
    });
    expect(outcome).toEqual({ type: 'unavailable' });
    expect(clearBiometricCredentials).toHaveBeenCalledTimes(1);
  });

  it('keeps the credential on network errors and rate limits', async () => {
    (getBiometricDeviceToken as jest.Mock).mockResolvedValue({ status: 'ok', deviceToken: DEVICE_TOKEN, meta: META });
    const offline = axiosError();
    const limited = axiosError(429);
    client.post.mockRejectedValueOnce(offline).mockRejectedValueOnce(limited);
    const { result } = setup();
    await settle();

    await act(async () => {
      await expect(result.current.signInWithBiometric(PROMPT)).rejects.toBe(offline);
      await expect(result.current.signInWithBiometric(PROMPT)).rejects.toBe(limited);
    });
    expect(clearBiometricCredentials).not.toHaveBeenCalled();
  });

  it.each(['cancelled', 'unavailable'] as const)('calls nothing when the prompt is %s', async (status) => {
    (getBiometricDeviceToken as jest.Mock).mockResolvedValue({ status });
    const { result } = setup();
    await settle();

    let outcome: unknown;
    await act(async () => {
      outcome = await result.current.signInWithBiometric(PROMPT);
    });
    expect(outcome).toEqual({ type: status });
    expect(client.post).not.toHaveBeenCalled();
  });
});

describe('enableBiometricLogin', () => {
  async function signedIn() {
    client.post.mockResolvedValueOnce({ data: TOKENS });
    const hook = setup();
    await settle();
    await act(async () => {
      await hook.result.current.signIn('user@example.org', 'Passw0rd!');
    });
    client.post.mockClear();
    return hook;
  }

  it('sends the password to the backend only and stores the returned credential', async () => {
    const { result } = await signedIn();
    client.post.mockResolvedValueOnce({
      data: { credential_id: 'cred-new', device_token: DEVICE_TOKEN, expires_at: '2027-03-22T00:00:00Z' },
    });

    await act(async () => {
      await result.current.enableBiometricLogin('Passw0rd!', PROMPT);
    });

    expect(client.post).toHaveBeenCalledWith(API_ENDPOINTS.auth.deviceCredentials, {
      password: 'Passw0rd!',
      device_label: 'Test Phone',
    });
    expect(saveBiometricDeviceCredential).toHaveBeenCalledWith('user@example.org', 'cred-new', DEVICE_TOKEN, PROMPT);
    const stored = JSON.stringify((saveBiometricDeviceCredential as jest.Mock).mock.calls);
    expect(stored).not.toContain('Passw0rd!');
    expect(client.delete).not.toHaveBeenCalled();
  });

  it('revokes the previous credential of this device after storing the new one', async () => {
    const { result } = await signedIn();
    (getBiometricMeta as jest.Mock).mockResolvedValue(META);
    client.post.mockResolvedValueOnce({
      data: { credential_id: 'cred-new', device_token: DEVICE_TOKEN, expires_at: '2027-03-22T00:00:00Z' },
    });

    await act(async () => {
      await result.current.enableBiometricLogin('Passw0rd!', PROMPT);
    });
    expect(client.delete).toHaveBeenCalledWith(`${API_ENDPOINTS.auth.deviceCredentials}/cred-old`);
  });

  it('stores nothing when the backend refuses the password', async () => {
    const { result } = await signedIn();
    const refused = axiosError(401);
    client.post.mockRejectedValueOnce(refused);

    await act(async () => {
      await expect(result.current.enableBiometricLogin('wrong', PROMPT)).rejects.toBe(refused);
    });
    expect(saveBiometricDeviceCredential).not.toHaveBeenCalled();
  });

  it('refuses when nobody is signed in', async () => {
    const { result } = setup();
    await settle();
    await act(async () => {
      await expect(result.current.enableBiometricLogin('x', PROMPT)).rejects.toThrow('Not authenticated');
    });
    expect(client.post).not.toHaveBeenCalled();
  });
});

describe('revocation', () => {
  it('disable revokes server side then wipes locally, even if the call fails', async () => {
    (getBiometricMeta as jest.Mock).mockResolvedValue(META);
    client.delete.mockRejectedValueOnce(axiosError());
    const { result } = setup();
    await settle();

    await act(async () => {
      await result.current.disableBiometricLogin();
    });
    expect(client.delete).toHaveBeenCalledWith(`${API_ENDPOINTS.auth.deviceCredentials}/cred-old`);
    expect(clearBiometricCredentials).toHaveBeenCalledTimes(1);
  });

  it('sign-out revokes the device credential before ending the session', async () => {
    (getBiometricMeta as jest.Mock).mockResolvedValue(META);
    client.post.mockResolvedValue({ data: {} });
    const { result } = setup();
    await settle();

    await act(async () => {
      await result.current.signOut();
    });
    const deleteOrder = client.delete.mock.invocationCallOrder[0];
    const logoutCall = client.post.mock.calls.findIndex(([url]) => url === API_ENDPOINTS.auth.logout);
    expect(logoutCall).toBeGreaterThanOrEqual(0);
    expect(deleteOrder).toBeLessThan(client.post.mock.invocationCallOrder[logoutCall]);
    expect(clearBiometricCredentials).toHaveBeenCalled();
  });
});

describe('bootstrap', () => {
  it('purges legacy plaintext-password entries at every start', async () => {
    setup();
    await settle();
    expect(purgeLegacyPasswordCredentials).toHaveBeenCalledTimes(1);
  });

  it('keeps the device credential when the session has expired', async () => {
    (getAccessToken as jest.Mock).mockResolvedValue('expired-access');
    (getUserProfile as jest.Mock).mockReturnValue(PROFILE);
    client.get.mockRejectedValueOnce(axiosError(401));
    const { result } = setup();
    await settle();
    await settle();

    expect(result.current.isAuthenticated).toBe(false);
    expect(clearBiometricCredentials).not.toHaveBeenCalled();
  });
});
