/**
 * Mandatory password change (backend migration 338) — inspector AuthProvider.
 *
 * Security invariants pinned here:
 * - a `password_change_required` answer never stores tokens;
 * - the restricted change token is only sent to the forced-change endpoints;
 * - the session opened after the change still passes the inspection-permission
 *   gate (a citizen cannot reach the inspector app through this path);
 * - the biometric refresh token is saved under the real e-mail, never the
 *   masked one the server echoes back;
 * - cancelling forgets the token.
 */
import React from 'react';
import { act, renderHook } from '@testing-library/react-native';

import { AuthProvider } from '@core/auth/auth-provider';
import { useAuth } from '@core/hooks/use-auth';
import { API_ENDPOINTS } from '@core/api/endpoints';
import { apiGet, apiPost } from '@core/api/client';
import { setTokens } from '@core/auth/auth-storage';
import { saveBiometricToken } from '@core/security/biometric-login';

jest.mock('@core/api/client', () => ({ apiGet: jest.fn(), apiPost: jest.fn() }));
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
  saveBiometricToken: jest.fn(async () => undefined),
  updateBiometricToken: jest.fn(async () => undefined),
}));
jest.mock('@core/observability/logrocket', () => ({ identifyLogRocket: jest.fn() }));

const post = apiPost as jest.Mock;
const get = apiGet as jest.Mock;

const REAL_EMAIL = 'agent@example.org';
const CHANGE_REQUIRED = {
  password_change_required: true,
  change_token: 'restricted-change-token',
  email: 'a***@example.org',
  expires_in: 900,
  message: 'change required',
};
const tokens = (permissions: string[]) => ({
  access_token: 'access-1',
  refresh_token: 'refresh-1',
  token_type: 'bearer',
  expires_in: 1800,
  user: { id: 'u-1', email: REAL_EMAIL, role: 'ministry_agent', permissions },
});

function setup() {
  const wrapper = ({ children }: { children: React.ReactNode }) => <AuthProvider>{children}</AuthProvider>;
  return renderHook(() => useAuth(), { wrapper });
}

async function settle(): Promise<void> {
  await act(async () => undefined);
}

describe('inspector AuthProvider — mandatory password change', () => {
  beforeEach(() => {
    get.mockResolvedValue({}); // /profiles/me enrichment
  });

  it('holds the change without storing tokens', async () => {
    post.mockResolvedValueOnce(CHANGE_REQUIRED);
    const { result } = setup();
    await settle();

    let outcome: unknown;
    await act(async () => {
      outcome = await result.current.signIn(REAL_EMAIL, 'Old-Passw0rd!');
    });

    expect(outcome).toEqual({ passwordChangeRequired: true });
    expect(result.current.pendingPasswordChangeEmail).toBe(CHANGE_REQUIRED.email);
    expect(result.current.isAuthenticated).toBe(false);
    expect(setTokens).not.toHaveBeenCalled();
  });

  it('completes the change, opens the session and saves biometrics under the real e-mail', async () => {
    post
      .mockResolvedValueOnce(CHANGE_REQUIRED)
      .mockResolvedValueOnce({ message: 'sent' })
      .mockResolvedValueOnce(tokens(['inspection.create']));
    const { result } = setup();
    await settle();

    await act(async () => {
      await result.current.signIn(REAL_EMAIL, 'Old-Passw0rd!');
    });
    await act(async () => {
      await result.current.requestForcedPasswordChange();
    });
    await act(async () => {
      await result.current.completeForcedPasswordChange('123456', 'New-Passw0rd!');
    });

    expect(post).toHaveBeenNthCalledWith(2, API_ENDPOINTS.auth.forcedPasswordChangeRequest, {
      change_token: CHANGE_REQUIRED.change_token,
    });
    expect(post).toHaveBeenNthCalledWith(3, API_ENDPOINTS.auth.forcedPasswordChangeConfirm, {
      change_token: CHANGE_REQUIRED.change_token,
      verification_code: '123456',
      new_password: 'New-Passw0rd!',
    });
    expect(setTokens).toHaveBeenCalledWith('access-1', 'refresh-1');
    expect(saveBiometricToken).toHaveBeenCalledWith(REAL_EMAIL, 'refresh-1');
    expect(result.current.isAuthenticated).toBe(true);
    expect(result.current.pendingPasswordChangeEmail).toBeNull();
  });

  it('keeps the inspection-permission gate after the change', async () => {
    post.mockResolvedValueOnce(CHANGE_REQUIRED).mockResolvedValueOnce(tokens(['service_request.view_own']));
    const { result } = setup();
    await settle();

    await act(async () => {
      await result.current.signIn(REAL_EMAIL, 'Old-Passw0rd!');
    });
    await act(async () => {
      await expect(
        result.current.completeForcedPasswordChange('123456', 'New-Passw0rd!'),
      ).rejects.toThrow(/permisos de inspeccion/);
    });

    expect(setTokens).not.toHaveBeenCalled();
    expect(saveBiometricToken).not.toHaveBeenCalled();
    expect(result.current.isAuthenticated).toBe(false);
  });

  it('keeps the real e-mail across 2FA before the change', async () => {
    post
      .mockResolvedValueOnce({ requires_2fa: true, temp_token: 'temp-2fa' })
      .mockResolvedValueOnce(CHANGE_REQUIRED)
      .mockResolvedValueOnce(tokens(['inspection.view_own']));
    const { result } = setup();
    await settle();

    let first: unknown;
    let second: unknown;
    await act(async () => {
      first = await result.current.signIn(REAL_EMAIL, 'Old-Passw0rd!');
    });
    await act(async () => {
      second = await result.current.verify2fa('temp-2fa', '654321');
    });
    await act(async () => {
      await result.current.completeForcedPasswordChange('123456', 'New-Passw0rd!');
    });

    expect(first).toEqual({ requires2fa: true, tempToken: 'temp-2fa' });
    expect(second).toEqual({ passwordChangeRequired: true });
    expect(saveBiometricToken).toHaveBeenCalledWith(REAL_EMAIL, 'refresh-1');
  });

  it('forgets the restricted token on cancel', async () => {
    post.mockResolvedValueOnce(CHANGE_REQUIRED);
    const { result } = setup();
    await settle();

    await act(async () => {
      await result.current.signIn(REAL_EMAIL, 'Old-Passw0rd!');
    });
    act(() => result.current.cancelForcedPasswordChange());

    expect(result.current.pendingPasswordChangeEmail).toBeNull();
    await expect(result.current.requestForcedPasswordChange()).rejects.toThrow('No pending password change');
    await expect(
      result.current.completeForcedPasswordChange('123456', 'New-Passw0rd!'),
    ).rejects.toThrow('No pending password change');
    expect(post).toHaveBeenCalledTimes(1);
  });
});
