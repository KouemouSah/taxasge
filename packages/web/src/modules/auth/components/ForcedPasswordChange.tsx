'use client'

/**
 * Mandatory password change (backend migration 338).
 *
 * Shown in place of the login form when /auth/login (or /auth/login/2fa-verify)
 * answers `password_change_required`. The restricted `change_token` only
 * unlocks /auth/password/forced-change/{request,confirm}; on success the
 * backend returns a normal TokenResponse and the caller finishes the login.
 *
 * Compact single-card layout: fits a laptop viewport without scrolling.
 */
import { useEffect, useRef, useState } from 'react'
import { useForm } from 'react-hook-form'
import { zodResolver } from '@hookform/resolvers/zod'
import { z } from 'zod'
import { useTranslations } from 'next-intl'
import { Check, KeyRound, Loader2, Mail, X } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Form, FormControl, FormField, FormItem, FormLabel, FormMessage } from '@/components/ui/form'
import { AuthApiError, authApi } from '@/core/api/auth'
import type { PasswordChangeRequiredResponse, TokenResponse } from '@/core/api/auth'

/** Mirrors PasswordService.check_password_strength character classes (backend). */
export const PASSWORD_RULES = [
  { key: 'ruleLength', test: (p: string) => p.length >= 8 },
  { key: 'ruleUpper', test: (p: string) => /[A-Z]/.test(p) },
  { key: 'ruleLower', test: (p: string) => /[a-z]/.test(p) },
  { key: 'ruleDigit', test: (p: string) => /[0-9]/.test(p) },
  { key: 'ruleSpecial', test: (p: string) => /[^A-Za-z0-9]/.test(p) },
] as const

/** Maps the backend's stable error_code to an i18n key of auth.forcedChange. */
export function forcedChangeErrorKey(error: unknown): string {
  const code = error instanceof AuthApiError ? error.code : undefined
  switch (code) {
    case 'ERR_PASSWORD_CHANGE_SESSION_EXPIRED': return 'sessionExpired'
    case 'ERR_INVALID_VERIFICATION': return 'invalidCode'
    case 'ERR_WEAK_PASSWORD': return 'weakPassword'
    case 'ERR_PASSWORD_REUSED': return 'reusedPassword'
    case 'ERR_TOO_MANY_ATTEMPTS': return 'tooManyAttempts'
    default: return 'genericError'
  }
}

interface Props {
  challenge: PasswordChangeRequiredResponse
  onSuccess: (session: TokenResponse) => void
  /** 'expired': the change session is no longer valid; 'user': the user went back. */
  onCancel: (reason: 'expired' | 'user') => void
}

export function ForcedPasswordChange({ challenge, onSuccess, onCancel }: Props) {
  const t = useTranslations('auth.forcedChange')

  const schema = z
    .object({
      code: z.string().regex(/^\d{6}$/, t('invalidCode')),
      password: z.string().max(128).refine(p => PASSWORD_RULES.every(r => r.test(p)), t('weakPassword')),
      confirm: z.string(),
    })
    .refine(v => v.confirm === v.password, { path: ['confirm'], message: t('mismatch') })
  type Values = z.infer<typeof schema>

  const form = useForm<z.input<typeof schema>, unknown, z.output<typeof schema>>({
    resolver: zodResolver(schema),
    defaultValues: { code: '', password: '', confirm: '' },
    mode: 'onTouched',
  })
  const password = form.watch('password')

  const [codeSent, setCodeSent] = useState(false)
  const [sending, setSending] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const autoSent = useRef(false)

  const fail = (err: unknown) => {
    const key = forcedChangeErrorKey(err)
    if (key === 'sessionExpired') {
      onCancel('expired')
      return
    }
    setError(t(key))
  }

  const sendCode = async () => {
    setSending(true)
    setError(null)
    try {
      await authApi.requestForcedPasswordChange(challenge.change_token)
      setCodeSent(true)
    } catch (err) {
      fail(err)
    } finally {
      setSending(false)
    }
  }

  // Send the code once on arrival: the user already proved the password.
  useEffect(() => {
    if (!autoSent.current) {
      autoSent.current = true
      void sendCode()
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps -- run once per challenge
  }, [challenge.change_token])

  const onSubmit = async (values: Values) => {
    setError(null)
    try {
      const session = await authApi.confirmForcedPasswordChange({
        change_token: challenge.change_token,
        verification_code: values.code,
        new_password: values.password,
      })
      onSuccess(session)
    } catch (err) {
      fail(err)
    }
  }

  const submitting = form.formState.isSubmitting

  return (
    <Card className="w-full max-w-md" data-testid="forced-password-change">
      <CardHeader className="space-y-1 pb-3">
        <CardTitle className="flex items-center gap-2 text-xl">
          <KeyRound className="h-5 w-5 text-primary" aria-hidden />
          {t('title')}
        </CardTitle>
        <CardDescription>{t('subtitle')}</CardDescription>
      </CardHeader>
      <CardContent>
        <Form {...form}>
          <form onSubmit={form.handleSubmit(onSubmit)} className="space-y-3" noValidate>
            <p className="flex items-center gap-2 text-sm text-muted-foreground" aria-live="polite">
              <Mail className="h-4 w-4 shrink-0" aria-hidden />
              {codeSent ? t('codeSentTo', { email: challenge.email }) : t('sending')}
            </p>

            <FormField
              control={form.control}
              name="code"
              render={({ field }) => (
                <FormItem>
                  <FormLabel>{t('code')}</FormLabel>
                  <div className="flex gap-2">
                    <FormControl>
                      <Input
                        {...field}
                        inputMode="numeric"
                        autoComplete="one-time-code"
                        maxLength={6}
                        onChange={e => field.onChange(e.target.value.replace(/\D/g, '').slice(0, 6))}
                        className="font-mono tracking-widest"
                        autoFocus
                      />
                    </FormControl>
                    <Button type="button" variant="outline" onClick={sendCode} disabled={sending} className="shrink-0">
                      {sending ? <Loader2 className="h-4 w-4 animate-spin" aria-hidden /> : t(codeSent ? 'resendCode' : 'sendCode')}
                    </Button>
                  </div>
                  <FormMessage />
                </FormItem>
              )}
            />

            <div className="grid gap-3 sm:grid-cols-2">
              <FormField
                control={form.control}
                name="password"
                render={({ field }) => (
                  <FormItem>
                    <FormLabel>{t('newPassword')}</FormLabel>
                    <FormControl>
                      <Input {...field} type="password" autoComplete="new-password" maxLength={128} />
                    </FormControl>
                  </FormItem>
                )}
              />
              <FormField
                control={form.control}
                name="confirm"
                render={({ field }) => (
                  <FormItem>
                    <FormLabel>{t('confirmPassword')}</FormLabel>
                    <FormControl>
                      <Input {...field} type="password" autoComplete="new-password" maxLength={128} />
                    </FormControl>
                    <FormMessage />
                  </FormItem>
                )}
              />
            </div>

            <ul className="grid grid-cols-2 gap-x-3 gap-y-1 text-xs" aria-label={t('rulesLabel')}>
              {PASSWORD_RULES.map(r => {
                const ok = r.test(password)
                return (
                  <li key={r.key} className={`flex items-center gap-1 ${ok ? 'text-success-subtle-foreground' : 'text-muted-foreground'}`}>
                    {ok ? <Check className="h-3 w-3" aria-hidden /> : <X className="h-3 w-3" aria-hidden />}
                    {t(r.key)}
                  </li>
                )
              })}
            </ul>

            {error && (
              <p role="alert" className="rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-sm text-destructive">
                {error}
              </p>
            )}

            <div className="flex flex-col-reverse gap-2 pt-1 sm:flex-row sm:justify-between">
              <Button type="button" variant="ghost" onClick={() => onCancel('user')}>{t('cancel')}</Button>
              <Button type="submit" disabled={!codeSent || submitting}>
                {submitting && <Loader2 className="mr-2 h-4 w-4 animate-spin" aria-hidden />}
                {submitting ? t('submitting') : t('submit')}
              </Button>
            </div>
          </form>
        </Form>
      </CardContent>
    </Card>
  )
}
