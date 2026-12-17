/**
 * Auth Zod Validation Schemas - Facil Inspeccion
 *
 * Aligned with backend Pydantic models:
 * - packages/backend/app/modules/auth/api/auth_routes.py (LoginRequest)
 * - packages/backend/app/modules/auth/models/auth_models.py
 *
 * IMPORTANT: Constraints MUST match backend exactly to prevent
 * client-side validation passing but server-side rejecting.
 *
 * Inspector app only uses login + 2FA (no registration — agents are
 * created by admin). Schemas kept minimal to match actual usage.
 */

import { z } from 'zod';

// ---------------------------------------------------------------------------
// Auth Schemas
// ---------------------------------------------------------------------------

/** POST /auth/login — LoginRequest (email + password) */
export const loginSchema = z.object({
  email: z
    .string()
    .min(1, 'auth.emailRequired')
    .email('auth.invalidEmail'),
  password: z
    .string()
    .min(1, 'auth.passwordRequired'),
});

/** POST /auth/login/2fa-verify — 6-digit TOTP code */
export const twoFactorSchema = z.object({
  code: z
    .string()
    .min(1, 'auth.codeRequired')
    .regex(/^\d{6}$/, 'auth.invalidTwoFactorCode'),
});

/**
 * Password character classes enforced by backend
 * PasswordService.check_password_strength (min 8, upper, lower, digit, special).
 */
export const PASSWORD_RULES = [
  { key: 'ruleLength', test: (p: string) => p.length >= 8 },
  { key: 'ruleUpper', test: (p: string) => /[A-Z]/.test(p) },
  { key: 'ruleLower', test: (p: string) => /[a-z]/.test(p) },
  { key: 'ruleDigit', test: (p: string) => /[0-9]/.test(p) },
  { key: 'ruleSpecial', test: (p: string) => /[^A-Za-z0-9]/.test(p) },
] as const;

/** POST /auth/password/forced-change/confirm — mandatory change (migration 338) */
export const forcedPasswordChangeSchema = z
  .object({
    verification_code: z.string().regex(/^\d{6}$/, 'auth.forcedChange.invalidCode'),
    new_password: z
      .string()
      .max(128)
      .refine((p) => PASSWORD_RULES.every((r) => r.test(p)), 'auth.forcedChange.weakPassword'),
    confirm_password: z.string(),
  })
  .refine((d) => d.new_password === d.confirm_password, {
    message: 'auth.forcedChange.mismatch',
    path: ['confirm_password'],
  });

// ---------------------------------------------------------------------------
// Inferred Types
// ---------------------------------------------------------------------------

export type LoginInput = z.infer<typeof loginSchema>;
export type TwoFactorInput = z.infer<typeof twoFactorSchema>;
export type ForcedPasswordChangeInput = z.infer<typeof forcedPasswordChangeSchema>;
