/**
 * Biometric quick login — device credential, NEVER the password.
 *
 * MobSF finding: the app used to keep the user's e-mail AND PASSWORD in the
 * keystore and replay a password login after a fingerprint check. Once the
 * keystore was unlocked (rooted device, extraction, backup) the password —
 * permanent and often reused — was exposed.
 *
 * Now (backend migration 365):
 * 1. The user enables biometrics with the CURRENT password; the backend
 *    re-checks it and returns a random device secret (256 bits, 90 days).
 * 2. The secret is stored behind the OS biometric gate
 *    (`requireAuthentication`): reading it shows the system prompt.
 * 3. Biometric login sends the secret to /auth/device-login. 2FA still applies.
 * 4. The server revokes it on sign-out, "log out everywhere", any password
 *    change, suspension, or when the user disables biometrics.
 *
 * Non-secret metadata (masked display e-mail, credential id used to revoke
 * without a biometric prompt) is stored without the biometric gate.
 *
 * This module only manages device storage; the API calls live in AuthProvider.
 */

import * as SecureStore from 'expo-secure-store';
import * as LocalAuthentication from 'expo-local-authentication';

const KEYS = {
  /** Device secret — biometric-gated. */
  TOKEN: 'biometric_device_token',
  /** JSON { email, credentialId } — not secret, readable without prompt. */
  META: 'biometric_device_meta',
} as const;

/** Entries written by previous app versions (plaintext password). Purged. */
const LEGACY_KEYS = ['biometric_login_email', 'biometric_login_pass'] as const;

const META_OPTIONS: SecureStore.SecureStoreOptions = {
  keychainAccessible: SecureStore.AFTER_FIRST_UNLOCK,
};

function tokenOptions(prompt: string): SecureStore.SecureStoreOptions {
  return {
    keychainAccessible: SecureStore.WHEN_UNLOCKED_THIS_DEVICE_ONLY,
    requireAuthentication: true,
    authenticationPrompt: prompt,
  };
}

export interface BiometricDeviceMeta {
  email: string;
  credentialId: string;
}

export type BiometricTokenResult =
  | { status: 'ok'; deviceToken: string; meta: BiometricDeviceMeta }
  /** User cancelled the system prompt. */
  | { status: 'cancelled' }
  /** No usable credential (never enabled, or the keystore key was invalidated,
   *  e.g. a new fingerprint was enrolled) — local entries are cleared. */
  | { status: 'unavailable' };

/** Biometric hardware present AND at least one biometric enrolled. */
export async function isBiometricAvailable(): Promise<boolean> {
  const hasHardware = await LocalAuthentication.hasHardwareAsync();
  if (!hasHardware) return false;
  return LocalAuthentication.isEnrolledAsync();
}

/**
 * Delete the plaintext-password entries of previous versions. Idempotent;
 * called at every app start. A user who had biometrics enabled re-enables
 * them once (the new flow asks for the current password).
 */
export async function purgeLegacyPasswordCredentials(): Promise<void> {
  await Promise.all(LEGACY_KEYS.map((k) => SecureStore.deleteItemAsync(k).catch(() => undefined)));
}

export async function getBiometricMeta(): Promise<BiometricDeviceMeta | null> {
  try {
    const raw = await SecureStore.getItemAsync(KEYS.META, META_OPTIONS);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as Partial<BiometricDeviceMeta>;
    if (typeof parsed.email !== 'string' || typeof parsed.credentialId !== 'string') return null;
    return { email: parsed.email, credentialId: parsed.credentialId };
  } catch {
    return null;
  }
}

/** True when a device credential is stored (no biometric prompt). */
export async function hasBiometricCredentials(): Promise<boolean> {
  return (await getBiometricMeta()) !== null;
}

/** Store the credential issued by POST /auth/device-credentials. */
export async function saveBiometricDeviceCredential(
  email: string,
  credentialId: string,
  deviceToken: string,
  prompt: string,
): Promise<void> {
  await SecureStore.setItemAsync(KEYS.TOKEN, deviceToken, tokenOptions(prompt));
  await SecureStore.setItemAsync(
    KEYS.META,
    JSON.stringify({ email, credentialId } satisfies BiometricDeviceMeta),
    META_OPTIONS,
  );
}

/**
 * Show the system biometric prompt and return the device secret.
 * The keystore itself enforces the prompt (requireAuthentication).
 */
export async function getBiometricDeviceToken(prompt: string): Promise<BiometricTokenResult> {
  const meta = await getBiometricMeta();
  if (!meta) return { status: 'unavailable' };
  let token: string | null;
  try {
    token = await SecureStore.getItemAsync(KEYS.TOKEN, tokenOptions(prompt));
  } catch (error) {
    // Cancel vs. invalidated key: the message is platform-specific; a cancel
    // must not wipe the credential, an invalidated key must.
    const msg = error instanceof Error ? error.message.toLowerCase() : '';
    if (msg.includes('cancel')) return { status: 'cancelled' };
    await clearBiometricCredentials();
    return { status: 'unavailable' };
  }
  if (!token) {
    await clearBiometricCredentials();
    return { status: 'unavailable' };
  }
  return { status: 'ok', deviceToken: token, meta };
}

/** Remove every local biometric entry (current and legacy). */
export async function clearBiometricCredentials(): Promise<void> {
  await Promise.all(
    [KEYS.TOKEN, KEYS.META, ...LEGACY_KEYS].map((k) =>
      SecureStore.deleteItemAsync(k).catch(() => undefined),
    ),
  );
}
