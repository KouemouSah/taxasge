/**
 * Mandatory password change (backend migration 338) — mobile AuthProvider.
 *
 * Security invariants pinned here:
 * - a `password_change_required` answer never stores tokens or marks the user
 *   authenticated;
 * - the restricted change token stays in memory and is only sent to the two
 *   forced-change endpoints;
 * - completing the change drops the biometric credentials (they hold the
 *   replaced password) and only then opens the session;
 * - cancelling forgets the token, so no further forced-change call is possible.
 */
import React from 'react';
import { act, renderHook } from '@testing-library/react-native';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';

import { AuthProvider } from '@core/auth/auth-provider';
import { useAuth } from '@core/hooks/use-auth';
import { API_ENDPOINTS } from '@core/api/endpoints';
import apiClient from '@core/api/client';
import { setTokens } from '@core/auth/auth-storage';
import { clearBiometricCredentials } from '@core/security/biometric-login';

jest.mock('@core/api/client', () => ({
  __esModule: true,
  default: { get: jest.fn(), post: jest.fn() },
}));
jest.mock('@core/auth/auth-storage', () => ({
  clearAllAuthData: jest.fn(async () => undefined),
  getAccessToken: jest.fn(async () => null),
  getRefreshToken: jest.fn(async () => null),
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

const client = apiClient as unknown as { get: jest.Mock; post: jest.Mock };

const CHANGE_REQUIRED = {
  password_change_required: true,
  change_token: 'restricted-change-token',
  email: 'u***@example.org',
  expires_in: 900,
  message: 'change required',
};
const PROFILE = { id: 'u-1', email: 'user@example.org', role: 'citizen', preferred_language: 'es' };
const TOKENS = {
  access_token: 'access-1',
  refresh_token: 'refresh-1',
  token_type: 'bearer',
  expires_in: 1800,
  user: PROFILE,
};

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
  // Let the bootstrap effect (no stored token → guest) resolve.
  await act(async () => undefined);
}

describe('mobile AuthProvider — mandatory password change', () => {
  beforeEach(() => {
    client.get.mockResolvedValue({ data: PROFILE });
  });

  it('holds the change without storing tokens when login answers password_change_required', async () => {
    client.post.mockResolvedValueOnce({ data: CHANGE_REQUIRED });
    const { result } = setup();
    await settle();

    let outcome: unknown;
    await act(async () => {
      outcome = await result.current.signIn('user@example.org', 'Old-Passw0rd!');
    });

    expect(outcome).toEqual({ type: 'password_change_required', email: CHANGE_REQUIRED.email });
    expect(result.current.pendingPasswordChangeEmail).toBe(CHANGE_REQUIRED.email);
    expect(result.current.isAuthenticated).toBe(false);
    expect(setTokens).not.toHaveBeenCalled();
  });

  it('sends the restricted token only to the forced-change endpoints, then opens the session', async () => {
    client.post
      .mockResolvedValueOnce({ data: CHANGE_REQUIRED }) // login
      .mockResolvedValueOnce({ data: { message: 'sent' } }) // request code
      .mockResolvedValueOnce({ data: TOKENS }); // confirm
    const { result } = setup();
    await settle();

    await act(async () => {
      await result.current.signIn('user@example.org', 'Old-Passw0rd!');
    });
    await act(async () => {
      await result.current.requestForcedPasswordChange();
    });
    await act(async () => {
      await result.current.completeForcedPasswordChange('123456', 'New-Passw0rd!');
    });

    expect(client.post).toHaveBeenNthCalledWith(2, API_ENDPOINTS.auth.forcedPasswordChangeRequest, {
      change_token: CHANGE_REQUIRED.change_token,
    });
    expect(client.post).toHaveBeenNthCalledWith(3, API_ENDPOINTS.auth.forcedPasswordChangeConfirm, {
      change_token: CHANGE_REQUIRED.change_token,
      verification_code: '123456',
      new_password: 'New-Passw0rd!',
    });
    expect(clearBiometricCredentials).toHaveBeenCalledTimes(1);
    expect(setTokens).toHaveBeenCalledWith('access-1', 'refresh-1');
    // Biometric device credentials (revoked server side) are dropped before the session opens.
    const clearOrder = (clearBiometricCredentials as jest.Mock).mock.invocationCallOrder[0];
    const storeOrder = (setTokens as jest.Mock).mock.invocationCallOrder[0];
    expect(clearOrder).toBeLessThan(storeOrder);
    expect(result.current.isAuthenticated).toBe(true);
    expect(result.current.pendingPasswordChangeEmail).toBeNull();
  });

  it('also holds the change when it is answered after 2FA', async () => {
    client.post.mockResolvedValueOnce({ data: CHANGE_REQUIRED });
    const { result } = setup();
    await settle();

    let outcome: unknown;
    await act(async () => {
      outcome = await result.current.verify2FA('temp-2fa', '654321');
    });

    expect(client.post).toHaveBeenCalledWith(API_ENDPOINTS.auth.login2faVerify, {
      temp_token: 'temp-2fa',
      code: '654321',
    });
    expect(outcome).toEqual({ type: 'password_change_required', email: CHANGE_REQUIRED.email });
    expect(setTokens).not.toHaveBeenCalled();
  });

  it('forgets the restricted token on cancel', async () => {
    client.post.mockResolvedValueOnce({ data: CHANGE_REQUIRED });
    const { result } = setup();
    await settle();

    await act(async () => {
      await result.current.signIn('user@example.org', 'Old-Passw0rd!');
    });
    act(() => result.current.cancelForcedPasswordChange());

    expect(result.current.pendingPasswordChangeEmail).toBeNull();
    await expect(result.current.requestForcedPasswordChange()).rejects.toThrow('No pending password change');
    await expect(
      result.current.completeForcedPasswordChange('123456', 'New-Passw0rd!'),
    ).rejects.toThrow('No pending password change');
    expect(client.post).toHaveBeenCalledTimes(1); // only the login
  });

  it('keeps the change pending when the confirmation is rejected', async () => {
    const rejection = Object.assign(new Error('bad code'), { isAxiosError: true });
    client.post.mockResolvedValueOnce({ data: CHANGE_REQUIRED }).mockRejectedValueOnce(rejection);
    const { result } = setup();
    await settle();

    await act(async () => {
      await result.current.signIn('user@example.org', 'Old-Passw0rd!');
    });
    await act(async () => {
      await expect(
        result.current.completeForcedPasswordChange('000000', 'New-Passw0rd!'),
      ).rejects.toBe(rejection);
    });

    expect(result.current.pendingPasswordChangeEmail).toBe(CHANGE_REQUIRED.email);
    expect(setTokens).not.toHaveBeenCalled();
    expect(clearBiometricCredentials).not.toHaveBeenCalled();
  });

  it('does not treat a malformed change answer as a pending change', async () => {
    // password_change_required without a string token must not be honoured.
    client.post.mockResolvedValueOnce({ data: { ...TOKENS, password_change_required: true } });
    const { result } = setup();
    await settle();

    let outcome: unknown;
    await act(async () => {
      outcome = await result.current.signIn('user@example.org', 'Passw0rd!');
    });

    expect(outcome).toEqual({ type: 'success' });
    expect(result.current.pendingPasswordChangeEmail).toBeNull();
  });
});
