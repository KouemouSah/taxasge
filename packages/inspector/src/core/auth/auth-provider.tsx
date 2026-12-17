/**
 * Auth Provider - Facil Inspeccion
 *
 * Manages authentication state with inspector role verification.
 * After login, verifies the user has inspection permissions.
 * Rejects login if user is not an inspection agent/supervisor.
 * HF-1: Enriches profile with agent context from /profiles/me.
 */

import React, { createContext, useCallback, useEffect, useMemo, useRef, useState } from 'react';

import { apiGet, apiPost } from '@core/api/client';
import { API_ENDPOINTS } from '@core/api/endpoints';
import {
  clearAllAuthData,
  getAccessToken,
  getRefreshToken,
  getUserProfile,
  setTokens,
  setUserProfile,
} from '@core/auth/auth-storage';
import { identifyLogRocket } from '@core/observability/logrocket';
import {
  clearBiometricCredentials,
  saveBiometricToken,
  updateBiometricToken,
} from '@core/security/biometric-login';
import type {
  PasswordChangeRequiredResponse,
  LogoutRequest,
  LogoutResponse,
  TokenRefreshResponse,
  TokenResponse,
  TwoFactorLoginResponse,
  UserProfile,
} from '@core/config/types';

const INSPECTION_PERMISSIONS = [
  'inspection.create',
  'inspection.view_own',
  'inspection.view_entity',
];

export interface AgentContext {
  entityCode: string;
  entityLocationId: string;
  locationCity: string;
  locationRegion: string;
  isMainOffice: boolean;
  ministryId: number | null;
}

export interface AuthContextValue {
  user: UserProfile | null;
  isAuthenticated: boolean;
  isLoading: boolean;
  isSupervisor: boolean;
  agentContext: AgentContext | null;
  signIn: (email: string, password: string) => Promise<SignInOutcome>;
  signInWithBiometric: (refreshToken: string, email: string) => Promise<void>;
  verify2fa: (tempToken: string, code: string) => Promise<SignInOutcome>;
  /** Masked e-mail of the pending mandatory password change, or null. */
  pendingPasswordChangeEmail: string | null;
  requestForcedPasswordChange: () => Promise<void>;
  completeForcedPasswordChange: (code: string, newPassword: string) => Promise<void>;
  cancelForcedPasswordChange: () => void;
  signOut: (allSessions?: boolean) => Promise<void>;
  refreshProfile: () => Promise<void>;
}

/** Outcome of signIn / verify2fa. */
export interface SignInOutcome {
  requires2fa?: boolean;
  tempToken?: string;
  /** Correct credentials but the password must be changed first (migration 338). */
  passwordChangeRequired?: boolean;
}

export const AuthContext = createContext<AuthContextValue | null>(null);

/**
 * Enrich a base UserProfile with agent-specific fields from /profiles/me.
 * Fails silently if the user has no agent profile (e.g., citizen on wrong app).
 */
async function enrichWithAgentProfile(base: UserProfile): Promise<UserProfile> {
  try {
    const agent = await apiGet<Record<string, unknown>>(API_ENDPOINTS.agents.profile);
    return {
      ...base,
      entity_location_id: agent.entity_location_id as string | undefined,
      entity_code: agent.entity_code as string | undefined,
      location_city: agent.location_city as string | undefined,
      location_region: agent.location_region as string | undefined,
      is_main_office: agent.is_main_office as boolean | undefined,
      ministry_id: (agent.ministry_id as number) ?? null,
      is_supervisor_agent: agent.is_supervisor as boolean | undefined,
    };
  } catch {
    // /profiles/me may 403/404 if user has no agent profile — not blocking
    return base;
  }
}

export function AuthProvider({ children }: { children: React.ReactNode }) {
  const [user, setUser] = useState<UserProfile | null>(getUserProfile);
  const [isLoading, setIsLoading] = useState(true);

  const isAuthenticated = !!user;
  const isSupervisor = useMemo(() => {
    if (!user?.permissions) return false;
    return user.permissions.includes('inspection.seal_approve') ||
      user.permissions.includes('inspection.view_entity');
  }, [user?.permissions]);

  const agentContext = useMemo<AgentContext | null>(() => {
    if (!user?.entity_code || !user?.entity_location_id) return null;
    return {
      entityCode: user.entity_code,
      entityLocationId: user.entity_location_id,
      locationCity: user.location_city ?? '',
      locationRegion: user.location_region ?? '',
      isMainOffice: user.is_main_office ?? false,
      ministryId: user.ministry_id ?? null,
    };
  }, [user?.entity_code, user?.entity_location_id, user?.location_city, user?.location_region, user?.is_main_office, user?.ministry_id]);

  // LogRocket — attach (non-PII) user context to the active session.
  // id + role + locale only; never email / phone / NIF.
  useEffect(() => {
    if (user) {
      identifyLogRocket({
        id: String(user.id),
        role: user.role,
        locale: user.preferred_language,
      });
    } else if (!isLoading) {
      identifyLogRocket(null);
    }
  }, [user, isLoading]);

  // Bootstrap: check stored tokens on mount
  useEffect(() => {
    let cancelled = false;

    async function bootstrap() {
      try {
        const token = await getAccessToken();
        if (!token) {
          if (!cancelled) {
            setUser(null);
            setIsLoading(false);
          }
          return;
        }

        try {
          const profile = await apiGet<UserProfile>(API_ENDPOINTS.users.profile);

          if (!cancelled) {
            // Verify inspection permissions
            const perms = profile.permissions ?? [];
            const hasInspection = perms.some((p) => INSPECTION_PERMISSIONS.includes(p));
            if (!hasInspection) {
              await clearAllAuthData();
              setUser(null);
            } else {
              const enriched = await enrichWithAgentProfile(profile);
              setUserProfile(enriched);
              setUser(enriched);
            }
          }
        } catch {
          // Network timeout or error - use cached profile if available
          if (!cancelled) {
            const cached = getUserProfile();
            if (cached) {
              setUser(cached);
            } else {
              setUser(null);
            }
          }
        }
      } finally {
        if (!cancelled) setIsLoading(false);
      }
    }

    bootstrap();
    return () => { cancelled = true; };
  }, []);

  // Mandatory password change: the restricted token and the real e-mail stay
  // in memory only (never in navigation params or secure storage).
  const changeTokenRef = useRef<string | null>(null);
  const changeEmailRef = useRef<string | null>(null);
  const [pendingPasswordChangeEmail, setPendingPasswordChangeEmail] = useState<string | null>(null);

  /** Inspection permission gate + tokens + agent profile + biometric refresh token. */
  async function establishSession(tokenResponse: TokenResponse, email: string): Promise<void> {
    const profile = tokenResponse.user;
    const perms = profile.permissions ?? [];
    const hasInspection = perms.some((p) => INSPECTION_PERMISSIONS.includes(p));
    if (!hasInspection) {
      throw new Error('Su cuenta no tiene permisos de inspeccion. Contacte al administrador.');
    }

    await setTokens(tokenResponse.access_token, tokenResponse.refresh_token);
    const enriched = await enrichWithAgentProfile(profile);
    setUserProfile(enriched);
    setUser(enriched);

    // Save refresh token for biometric login (not password)
    await saveBiometricToken(email, tokenResponse.refresh_token);
  }

  /** Hold a mandatory-change challenge, if that is what the server answered. */
  function holdPasswordChange(data: unknown, email: string): SignInOutcome | null {
    const d = data as Partial<PasswordChangeRequiredResponse> | null;
    if (!d || d.password_change_required !== true || typeof d.change_token !== 'string') return null;
    changeTokenRef.current = d.change_token;
    changeEmailRef.current = email;
    setPendingPasswordChangeEmail(d.email ?? '');
    return { passwordChangeRequired: true };
  }

  const signIn = useCallback(async (email: string, password: string): Promise<SignInOutcome> => {
    const response = await apiPost<TokenResponse | TwoFactorLoginResponse | PasswordChangeRequiredResponse>(
      API_ENDPOINTS.auth.login,
      { email, password },
    );

    if ('requires_2fa' in response && response.requires_2fa) {
      changeEmailRef.current = email;
      return { requires2fa: true, tempToken: response.temp_token };
    }

    const pending = holdPasswordChange(response, email);
    if (pending) return pending;

    await establishSession(response as TokenResponse, email);
    return {};
  }, []);

  const signInWithBiometric = useCallback(async (refreshToken: string, email: string) => {
    // Use stored refresh token to get new access + refresh tokens
    const response = await apiPost<TokenRefreshResponse>(
      API_ENDPOINTS.auth.refresh,
      { refresh_token: refreshToken },
    );

    const newAccessToken = response.access_token;
    const newRefreshToken = response.refresh_token;

    await setTokens(newAccessToken, newRefreshToken);

    // Fetch full profile with permissions
    const profile = response.user ?? await apiGet<UserProfile>(API_ENDPOINTS.users.profile);

    const perms = profile.permissions ?? [];
    const hasInspection = perms.some((p) => INSPECTION_PERMISSIONS.includes(p));
    if (!hasInspection) {
      await clearAllAuthData();
      await clearBiometricCredentials();
      throw new Error('Su cuenta no tiene permisos de inspeccion. Contacte al administrador.');
    }

    const enriched = await enrichWithAgentProfile(profile);
    setUserProfile(enriched);
    setUser(enriched);

    // Update biometric stored token with the new refresh token
    await updateBiometricToken(newRefreshToken);
  }, []);

  const verify2fa = useCallback(async (tempToken: string, code: string): Promise<SignInOutcome> => {
    const response = await apiPost<TokenResponse | PasswordChangeRequiredResponse>(
      API_ENDPOINTS.auth.login2faVerify,
      { temp_token: tempToken, code },
    );

    const email = changeEmailRef.current ?? '';
    const pending = holdPasswordChange(response, email);
    if (pending) return pending;

    const tokenResponse = response as TokenResponse;
    await establishSession(tokenResponse, email || tokenResponse.user.email);
    return {};
  }, []);

  const requestForcedPasswordChange = useCallback(async (): Promise<void> => {
    const changeToken = changeTokenRef.current;
    if (!changeToken) throw new Error('No pending password change');
    await apiPost(API_ENDPOINTS.auth.forcedPasswordChangeRequest, { change_token: changeToken });
  }, []);

  const completeForcedPasswordChange = useCallback(async (code: string, newPassword: string): Promise<void> => {
    const changeToken = changeTokenRef.current;
    if (!changeToken) throw new Error('No pending password change');
    const response = await apiPost<TokenResponse>(
      API_ENDPOINTS.auth.forcedPasswordChangeConfirm,
      { change_token: changeToken, verification_code: code, new_password: newPassword },
    );
    const email = changeEmailRef.current || response.user.email;
    changeTokenRef.current = null;
    changeEmailRef.current = null;
    setPendingPasswordChangeEmail(null);
    await establishSession(response, email);
  }, []);

  const cancelForcedPasswordChange = useCallback((): void => {
    changeTokenRef.current = null;
    changeEmailRef.current = null;
    setPendingPasswordChangeEmail(null);
  }, []);

  const signOut = useCallback(async (allSessions = false) => {
    try {
      const refreshToken = await getRefreshToken();
      const body: LogoutRequest = {
        refresh_token: refreshToken ?? undefined,
        all_sessions: allSessions,
      };
      await apiPost<LogoutResponse>(API_ENDPOINTS.auth.logout, body).catch(() => {});
    } finally {
      await clearBiometricCredentials();
      await clearAllAuthData();
      setUser(null);
    }
  }, []);

  const refreshProfile = useCallback(async () => {
    try {
      const profile = await apiGet<UserProfile>(API_ENDPOINTS.users.profile);
      const enriched = await enrichWithAgentProfile(profile);
      setUserProfile(enriched);
      setUser(enriched);
    } catch {
      // Silent fail - keep current profile
    }
  }, []);

  const value = useMemo<AuthContextValue>(() => ({
    user,
    isAuthenticated,
    isLoading,
    isSupervisor,
    agentContext,
    signIn,
    signInWithBiometric,
    verify2fa,
    pendingPasswordChangeEmail,
    requestForcedPasswordChange,
    completeForcedPasswordChange,
    cancelForcedPasswordChange,
    signOut,
    refreshProfile,
  }), [
    user, isAuthenticated, isLoading, isSupervisor, agentContext, signIn, signInWithBiometric, verify2fa,
    pendingPasswordChangeEmail, requestForcedPasswordChange, completeForcedPasswordChange,
    cancelForcedPasswordChange, signOut, refreshProfile,
  ]);

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}
