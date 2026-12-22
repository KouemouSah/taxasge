/**
 * Auth Provider
 *
 * React Context provider managing authentication state for the Facil mobile app.
 *
 * Responsibilities:
 * - Bootstrap auth state on app launch (check stored tokens)
 * - Sign in / sign up / sign out flows
 * - Automatic token validation on mount
 * - Refresh token rotation on expired access token
 * - Sync user profile to MMKV for fast access
 *
 * Security considerations (OWASP MASVS):
 * - Tokens stored in platform keychain via SecureStore
 * - Token validation on every cold start (no stale sessions)
 * - Refresh failure = forced sign out (no silent degradation)
 * - 2FA flow supported via temp_token exchange
 */

import React, {
  createContext,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import axios, { isAxiosError } from 'axios';
import { Platform } from 'react-native';
import * as Device from 'expo-device';
import { useQueryClient } from '@tanstack/react-query';

import { API_ENDPOINTS } from '@core/api/endpoints';
import { appConfig } from '@core/config/app';
import { extractApiError } from '@core/api/errors';
import {
  clearAllAuthData,
  getAccessToken,
  getRefreshToken,
  getUserProfile,
  setTokens,
  setUserProfile,
} from '@core/auth/auth-storage';
import {
  clearBiometricCredentials,
  getBiometricDeviceToken,
  getBiometricMeta,
  purgeLegacyPasswordCredentials,
  saveBiometricDeviceCredential,
} from '@core/security/biometric-login';
import { chatStore } from '@core/storage/mmkv';
import { clearAll as clearNotificationInbox } from '@core/notifications/notifications-storage';
import { setSentryUser } from '@core/observability/sentry';
import { identifyLogRocket } from '@core/observability/logrocket';
import { reportDeviceIntegrity } from '@core/security/device-integrity';
import type {
  DeviceEnrollResponse,
  PasswordChangeRequiredResponse,
  RegisterData,
  TokenRefreshResponse,
  TokenResponse,
  TwoFactorLoginResponse,
  UserProfile,
} from '@core/config/types';

// ---------------------------------------------------------------------------
// Lazy API client import
// ---------------------------------------------------------------------------

/**
 * We lazily import apiClient to avoid circular dependencies.
 * auth-storage is imported by the API interceptor, which is imported by apiClient.
 * By using a dynamic getter, we break the circular chain.
 *
 * Note: apiClient is the default export from @core/api/client.
 */
// Static import — avoids dynamic import() overhead during bootstrap
import apiClient from '@core/api/client';

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

interface AuthState {
  /** Current user profile, or null if not authenticated */
  user: UserProfile | null;
  /** Whether the user is fully authenticated (valid tokens + profile) */
  isAuthenticated: boolean;
  /** True during the initial token validation check on app launch */
  isLoading: boolean;
}

/** Result of signIn / verify2FA */
export type SignInResult =
  | { type: 'success' }
  | { type: 'requires_2fa'; tempToken: string }
  /** Correct credentials but the password must be changed first (migration 338).
   *  The restricted token stays inside the provider (memory only). */
  | { type: 'password_change_required'; email: string };

/** Result of signInWithBiometric. */
export type BiometricSignInResult =
  | SignInResult
  /** The user dismissed the system prompt — nothing changed. */
  | { type: 'cancelled' }
  /** No usable device credential (never enabled, revoked, expired, keystore
   *  invalidated). Local entries are cleared: sign in with the password. */
  | { type: 'unavailable' };

interface AuthContextValue extends AuthState {
  /** Sign in with email + password. May return 'requires_2fa'. */
  signIn: (email: string, password: string) => Promise<SignInResult>;
  /** Biometric quick login with the stored device credential (never a password). */
  signInWithBiometric: (prompt: string) => Promise<BiometricSignInResult>;
  /** Enable biometric login on this device; the backend re-checks the password. */
  enableBiometricLogin: (password: string, prompt: string) => Promise<void>;
  /** Disable biometric login: revoke server side (best effort) and clear locally. */
  disableBiometricLogin: () => Promise<void>;
  /** Complete 2FA verification after signIn returned 'requires_2fa'. */
  verify2FA: (tempToken: string, code: string) => Promise<SignInResult>;
  /** Masked e-mail of the pending mandatory change, or null. */
  pendingPasswordChangeEmail: string | null;
  /** E-mail the code for the pending mandatory change. */
  requestForcedPasswordChange: () => Promise<void>;
  /** Verify code + set the new password, then sign in. */
  completeForcedPasswordChange: (code: string, newPassword: string) => Promise<void>;
  /** Abandon the pending mandatory change. */
  cancelForcedPasswordChange: () => void;
  /** Register a new account. Requires prior email verification. */
  signUp: (data: RegisterData) => Promise<void>;
  /** Sign out: clear tokens, revoke session(s), reset state. */
  signOut: (allSessions?: boolean) => Promise<void>;
  /** Re-fetch user profile from the server (e.g., after settings change). */
  refreshUser: () => Promise<void>;
}

// ---------------------------------------------------------------------------
// Context
// ---------------------------------------------------------------------------

export const AuthContext = createContext<AuthContextValue | null>(null);
function getApiClient() {
  return apiClient;
}

// ---------------------------------------------------------------------------
// Provider Component
// ---------------------------------------------------------------------------

interface AuthProviderProps {
  children: React.ReactNode;
}

export function AuthProvider({ children }: AuthProviderProps) {
  const queryClient = useQueryClient();
  const [state, setState] = useState<AuthState>({
    user: null,
    isAuthenticated: false,
    isLoading: true,
  });

  // Prevent concurrent refresh attempts
  const isRefreshing = useRef(false);

  // Mandatory password change: the restricted token never leaves memory
  // (not in navigation params, not in secure storage).
  const changeTokenRef = useRef<string | null>(null);
  const [pendingPasswordChangeEmail, setPendingPasswordChangeEmail] = useState<string | null>(null);

  // -------------------------------------------------------------------
  // Bootstrap: validate stored tokens on mount
  // -------------------------------------------------------------------

  useEffect(() => {
    let cancelled = false;

    async function bootstrap() {
      const BOOTSTRAP_TIMEOUT_MS = 8000; // Max 8s for bootstrap — after that, show app with cached profile or guest

      // Older versions stored the plaintext password for biometrics: wipe it.
      void purgeLegacyPasswordCredentials();

      try {
        const accessToken = await getAccessToken();

        if (!accessToken) {
          if (!cancelled) {
            setState({ user: null, isAuthenticated: false, isLoading: false });
          }
          return;
        }

        // Try cached profile + quick token validation
        const cachedProfile = getUserProfile();
        if (cachedProfile && !cancelled) {
          // Show app immediately with cached data
          setState({ user: cachedProfile, isAuthenticated: true, isLoading: false });

          // Validate token in background — if expired, force logout immediately
          const client = getApiClient();
          client
            .get<UserProfile>(API_ENDPOINTS.users.profile, { timeout: BOOTSTRAP_TIMEOUT_MS })
            .then((res) => {
              if (!cancelled) {
                setUserProfile(res.data);
                setState((prev) => ({ ...prev, user: res.data }));
              }
            })
            .catch(async (err) => {
              if (cancelled) return;
              const status = err?.response?.status;
              // 401/403 = token expired → force logout
              // Also logout if refresh token was used and still failed (interceptor clears tokens)
              // The device credential survives a session expiry: that is
              // exactly when biometric quick login is useful. The server
              // still refuses it if revoked / expired / password changed.
              if (status === 401 || status === 403) {
                await clearAllAuthData();
                setState({ user: null, isAuthenticated: false, isLoading: false });
              }
              // Network error (timeout, offline) → keep cached profile
            });
          return;
        }

        // No cached profile — must fetch from network (with timeout)
        const client = await getApiClient();
        const controller = new AbortController();
        const timeoutId = setTimeout(() => controller.abort(), BOOTSTRAP_TIMEOUT_MS);

        try {
          const response = await client.get<UserProfile>(API_ENDPOINTS.users.profile, {
            signal: controller.signal,
            timeout: BOOTSTRAP_TIMEOUT_MS,
          });
          clearTimeout(timeoutId);
          const profile = response.data;
          setUserProfile(profile);

          if (!cancelled) {
            setState({ user: profile, isAuthenticated: true, isLoading: false });
          }
        } catch {
          clearTimeout(timeoutId);

          // If aborted (timeout), go to guest mode
          if (controller.signal.aborted) {
            if (!cancelled) {
              setState({ user: null, isAuthenticated: false, isLoading: false });
            }
            return;
          }

          // Access token might be expired — try refresh (with timeout)
          const refreshed = await attemptTokenRefresh();

          if (refreshed && !cancelled) {
            try {
              const retryResponse = await client.get<UserProfile>(API_ENDPOINTS.users.profile, {
                timeout: BOOTSTRAP_TIMEOUT_MS,
              });
              const profile = retryResponse.data;
              setUserProfile(profile);
              setState({ user: profile, isAuthenticated: true, isLoading: false });
            } catch {
              await clearAllAuthData();
              setState({ user: null, isAuthenticated: false, isLoading: false });
            }
          } else if (!cancelled) {
            await clearAllAuthData();
            setState({ user: null, isAuthenticated: false, isLoading: false });
          }
        }
      } catch {
        if (!cancelled) {
          await clearAllAuthData();
          setState({ user: null, isAuthenticated: false, isLoading: false });
        }
      }
    }

    void bootstrap();

    return () => {
      cancelled = true;
    };
  }, []);

  // -------------------------------------------------------------------
  // Token Refresh
  // -------------------------------------------------------------------

  async function attemptTokenRefresh(): Promise<boolean> {
    if (isRefreshing.current) return false;
    isRefreshing.current = true;

    try {
      const refreshToken = await getRefreshToken();
      if (!refreshToken) return false;

      // Use raw axios (not apiClient) to avoid response interceptors
      // triggering another refresh cycle on 401.
      const refreshUrl = `${appConfig.api.baseUrl}/api/${appConfig.api.version}${API_ENDPOINTS.auth.refresh}`;
      const response = await axios.post<TokenRefreshResponse>(
        refreshUrl,
        { refresh_token: refreshToken },
        {
          headers: { 'Content-Type': 'application/json' },
          timeout: 10_000,
        },
      );

      const { access_token, refresh_token } = response.data;
      await setTokens(access_token, refresh_token);

      // If the server returned updated user data, cache it
      if (response.data.user) {
        const cachedProfile = getUserProfile();
        if (cachedProfile) {
          const updatedProfile: UserProfile = {
            ...cachedProfile,
            ...(response.data.user as Partial<UserProfile>),
          };
          setUserProfile(updatedProfile);
        }
      }

      return true;
    } catch {
      return false;
    } finally {
      isRefreshing.current = false;
    }
  }

  // -------------------------------------------------------------------
  // Session helpers (shared by sign-in, 2FA and mandatory change)
  // -------------------------------------------------------------------

  /** Keep the restricted change token in memory and report the pending change. */
  function holdPasswordChange(data: unknown): SignInResult | null {
    const d = data as Partial<PasswordChangeRequiredResponse> | null;
    if (!d || d.password_change_required !== true || typeof d.change_token !== 'string') return null;
    changeTokenRef.current = d.change_token;
    const email = d.email ?? '';
    setPendingPasswordChangeEmail(email);
    return { type: 'password_change_required', email };
  }

  /** Store tokens, load the full profile and mark the user authenticated. */
  async function establishSession(tokenData: TokenResponse): Promise<void> {
    const client = await getApiClient();
    await setTokens(tokenData.access_token, tokenData.refresh_token);

    // Fetch full profile from /users/profile for complete data
    const profileResponse = await client.get<UserProfile>(API_ENDPOINTS.users.profile);
    const profile = profileResponse.data;

    setUserProfile(profile);
    setState({ user: profile, isAuthenticated: true, isLoading: false });
  }

  // -------------------------------------------------------------------
  // Sign In
  // -------------------------------------------------------------------

  const signIn = useCallback(
    async (email: string, password: string): Promise<SignInResult> => {
      const client = await getApiClient();

      const response = await client.post<
        TokenResponse | TwoFactorLoginResponse | PasswordChangeRequiredResponse
      >(API_ENDPOINTS.auth.login, { email, password });

      const data = response.data;

      // Check if 2FA is required
      if ('requires_2fa' in data && data.requires_2fa) {
        return { type: 'requires_2fa', tempToken: data.temp_token };
      }

      const pending = holdPasswordChange(data);
      if (pending) return pending;

      await establishSession(data as TokenResponse);
      return { type: 'success' };
    },
    [],
  );

  // -------------------------------------------------------------------
  // 2FA Verification
  // -------------------------------------------------------------------

  const verify2FA = useCallback(
    async (tempToken: string, code: string): Promise<SignInResult> => {
      const client = await getApiClient();

      const response = await client.post<TokenResponse | PasswordChangeRequiredResponse>(
        API_ENDPOINTS.auth.login2faVerify,
        { temp_token: tempToken, code },
      );

      const pending = holdPasswordChange(response.data);
      if (pending) return pending;

      await establishSession(response.data as TokenResponse);
      return { type: 'success' };
    },
    [],
  );

  // -------------------------------------------------------------------
  // Biometric quick login (backend migration 365 — device credential)
  // -------------------------------------------------------------------

  const signInWithBiometric = useCallback(
    async (prompt: string): Promise<BiometricSignInResult> => {
      const stored = await getBiometricDeviceToken(prompt);
      if (stored.status !== 'ok') return { type: stored.status };
      const client = await getApiClient();
      let data: TokenResponse | TwoFactorLoginResponse;
      try {
        const response = await client.post<TokenResponse | TwoFactorLoginResponse>(
          API_ENDPOINTS.auth.deviceLogin,
          { device_token: stored.deviceToken },
        );
        data = response.data;
      } catch (error) {
        // 401 = revoked / expired / password changed / account blocked:
        // the credential is dead, forget it. Other errors (network, 429) keep it.
        if (isAxiosError(error) && error.response?.status === 401) {
          await clearBiometricCredentials();
          return { type: 'unavailable' };
        }
        throw error;
      }
      if ('requires_2fa' in data && data.requires_2fa) {
        return { type: 'requires_2fa', tempToken: data.temp_token };
      }
      await establishSession(data as TokenResponse);
      return { type: 'success' };
    },
    [],
  );

  const enableBiometricLogin = useCallback(
    async (password: string, prompt: string): Promise<void> => {
      const email = state.user?.email;
      if (!email) throw new Error('Not authenticated');
      const client = await getApiClient();
      // Replace any previous credential of this device first.
      const previous = await getBiometricMeta();
      const response = await client.post<DeviceEnrollResponse>(
        API_ENDPOINTS.auth.deviceCredentials,
        {
          password,
          device_label: (Device.modelName ?? Platform.OS).slice(0, 100),
        },
      );
      const { credential_id, device_token } = response.data;
      await saveBiometricDeviceCredential(email, credential_id, device_token, prompt);
      if (previous && previous.credentialId !== credential_id) {
        await client
          .delete(`${API_ENDPOINTS.auth.deviceCredentials}/${previous.credentialId}`)
          .catch(() => undefined);
      }
    },
    [state.user?.email],
  );

  const disableBiometricLogin = useCallback(async (): Promise<void> => {
    const meta = await getBiometricMeta();
    if (meta) {
      const client = await getApiClient();
      await client
        .delete(`${API_ENDPOINTS.auth.deviceCredentials}/${meta.credentialId}`)
        .catch(() => undefined); // local wipe below is what matters on this device
    }
    await clearBiometricCredentials();
  }, []);

  // -------------------------------------------------------------------
  // Mandatory password change (backend migration 338)
  // -------------------------------------------------------------------

  const requestForcedPasswordChange = useCallback(async (): Promise<void> => {
    const changeToken = changeTokenRef.current;
    if (!changeToken) throw new Error('No pending password change');
    const client = await getApiClient();
    await client.post(API_ENDPOINTS.auth.forcedPasswordChangeRequest, { change_token: changeToken });
  }, []);

  const completeForcedPasswordChange = useCallback(
    async (code: string, newPassword: string): Promise<void> => {
      const changeToken = changeTokenRef.current;
      if (!changeToken) throw new Error('No pending password change');
      const client = await getApiClient();
      const response = await client.post<TokenResponse>(
        API_ENDPOINTS.auth.forcedPasswordChangeConfirm,
        { change_token: changeToken, verification_code: code, new_password: newPassword },
      );
      changeTokenRef.current = null;
      setPendingPasswordChangeEmail(null);
      // The password change revoked every device credential server side
      // (migration 365): drop the local copy, re-enable with the new password.
      await clearBiometricCredentials();
      await establishSession(response.data);
    },
    [],
  );

  const cancelForcedPasswordChange = useCallback((): void => {
    changeTokenRef.current = null;
    setPendingPasswordChangeEmail(null);
  }, []);

  // -------------------------------------------------------------------
  // Sign Up
  // -------------------------------------------------------------------

  const signUp = useCallback(
    async (data: RegisterData): Promise<void> => {
      const client = await getApiClient();

      const response = await client.post<TokenResponse>(
        API_ENDPOINTS.auth.register,
        data,
      );

      await setTokens(response.data.access_token, response.data.refresh_token);

      // Fetch full profile
      const profileResponse = await client.get<UserProfile>(API_ENDPOINTS.users.profile);
      const profile = profileResponse.data;

      setUserProfile(profile);
      setState({ user: profile, isAuthenticated: true, isLoading: false });
    },
    [],
  );

  // -------------------------------------------------------------------
  // Sign Out
  // -------------------------------------------------------------------

  const signOut = useCallback(async (allSessions = false): Promise<void> => {
    try {
      const refreshToken = await getRefreshToken();
      const client = await getApiClient();

      // Revoke this device's biometric credential before the session ends
      // (the DELETE needs the access token). Best effort.
      const bio = await getBiometricMeta();
      if (bio) {
        await client
          .delete(`${API_ENDPOINTS.auth.deviceCredentials}/${bio.credentialId}`)
          .catch(() => undefined);
      }

      // Best-effort server-side session revocation
      await client
        .post(API_ENDPOINTS.auth.logout, {
          refresh_token: refreshToken,
          all_sessions: allSessions,
        })
        .catch(() => {
          // Ignore logout API failures - we clear local state regardless
        });
    } catch {
      // Network error during logout - proceed with local cleanup
    } finally {
      await clearAllAuthData();
      await clearBiometricCredentials();
      // User-scoped local data must not survive into the next session on a
      // shared device (chat history, notification inbox).
      chatStore.clearAll();
      clearNotificationInbox();
      // Clear the React Query cache (in-memory + persisted MMKV bucket).
      // Without this, the next user's cold start would briefly read the
      // previous user's whitelisted entries from MMKV (dashboard,
      // service-requests). `queryClient.clear()` removes everything from the
      // in-memory cache; the next persistClient cycle on the empty store
      // overwrites the persisted bucket with an empty PersistedClient.
      queryClient.clear();
      setState({ user: null, isAuthenticated: false, isLoading: false });
    }
  }, [queryClient]);

  // -------------------------------------------------------------------
  // Refresh User Profile
  // -------------------------------------------------------------------

  const refreshUser = useCallback(async (): Promise<void> => {
    try {
      const client = await getApiClient();
      const response = await client.get<UserProfile>(API_ENDPOINTS.users.profile);
      const profile = response.data;

      setUserProfile(profile);
      setState((prev) => ({ ...prev, user: profile }));
    } catch (error) {
      const apiError = extractApiError(error);
      if (apiError.isAuthError) {
        await clearAllAuthData();
        setState({ user: null, isAuthenticated: false, isLoading: false });
      }
      // Non-auth errors: keep current state (stale profile is better than none)
    }
  }, []);

  // -------------------------------------------------------------------
  // Sentry user context — keep in sync with the auth state.
  // No PII (no email, no phone) — only id / role / preferred_language.
  // -------------------------------------------------------------------

  // Track the previous authenticated user id so we can detect a *new* login
  // (vs. just a profile refresh) and re-run the device integrity check.
  const lastReportedUserIdRef = useRef<string | null>(null);

  useEffect(() => {
    if (state.user) {
      const id = String(state.user.id);
      const role = state.user.role;
      const locale = state.user.preferred_language ?? undefined;
      setSentryUser({ id, role, locale });
      identifyLogRocket({ id, role, locale });
      // Refire device integrity on every fresh login (different user id, or
      // first sign-in this session). Cold-start case is still covered by
      // <DeferredEffects /> in the root layout — together they cover both
      // "first launch" and "user switched account".
      if (lastReportedUserIdRef.current !== id) {
        lastReportedUserIdRef.current = id;
        void reportDeviceIntegrity();
      }
    } else if (!state.isLoading) {
      setSentryUser(null);
      identifyLogRocket(null);
      lastReportedUserIdRef.current = null;
    }
  }, [state.user, state.isLoading]);

  // -------------------------------------------------------------------
  // Context Value (memoized to prevent unnecessary re-renders)
  // -------------------------------------------------------------------

  const value = useMemo<AuthContextValue>(
    () => ({
      ...state,
      signIn,
      signInWithBiometric,
      enableBiometricLogin,
      disableBiometricLogin,
      verify2FA,
      pendingPasswordChangeEmail,
      requestForcedPasswordChange,
      completeForcedPasswordChange,
      cancelForcedPasswordChange,
      signUp,
      signOut,
      refreshUser,
    }),
    [
      state, signIn, signInWithBiometric, enableBiometricLogin, disableBiometricLogin,
      verify2FA, pendingPasswordChangeEmail, requestForcedPasswordChange,
      completeForcedPasswordChange, cancelForcedPasswordChange, signUp, signOut, refreshUser,
    ],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}
