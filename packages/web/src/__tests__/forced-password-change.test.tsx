/**
 * Mandatory password change (backend migration 338): web client contract + UI.
 */
import { describe, it, expect, jest, beforeEach } from '@jest/globals'
import { render, screen, waitFor, fireEvent } from '@testing-library/react'
import { NextIntlClientProvider } from 'next-intl'
import type { AbstractIntlMessages } from 'next-intl'
import fr from '../../messages/fr.json'
import es from '../../messages/es.json'
import en from '../../messages/en.json'
import { AuthApiError, authApi, isPasswordChangeRequired } from '@/core/api/auth'
import type { PasswordChangeRequiredResponse } from '@/core/api/auth'
import {
  ForcedPasswordChange,
  PASSWORD_RULES,
  forcedChangeErrorKey,
} from '@/modules/auth/components/ForcedPasswordChange'

const CHALLENGE: PasswordChangeRequiredResponse = {
  password_change_required: true,
  change_token: 'x'.repeat(40),
  email: 'an***@example.com',
  expires_in: 900,
  message: 'Password change required before signing in.',
}

type FetchMock = jest.Mock<(input: RequestInfo | URL, init?: RequestInit) => Promise<Response>>

function jsonResponse(status: number, body: unknown): Response {
  return { ok: status < 400, status, json: async () => body } as Response
}

let fetchMock: FetchMock

beforeEach(() => {
  fetchMock = jest.fn() as FetchMock
  global.fetch = fetchMock as unknown as typeof fetch
})

function renderComponent(onSuccess = jest.fn(), onCancel = jest.fn()) {
  render(
    <NextIntlClientProvider locale="fr" messages={fr as unknown as AbstractIntlMessages}>
      <ForcedPasswordChange challenge={CHALLENGE} onSuccess={onSuccess} onCancel={onCancel} />
    </NextIntlClientProvider>,
  )
  return { onSuccess, onCancel }
}

describe('login response discrimination', () => {
  it('recognises the restricted response and nothing else', () => {
    expect(isPasswordChangeRequired(CHALLENGE)).toBe(true)
    expect(isPasswordChangeRequired({ requires_2fa: true, temp_token: 't' })).toBe(false)
    expect(isPasswordChangeRequired({ access_token: 'a', refresh_token: 'r' })).toBe(false)
    expect(isPasswordChangeRequired(null)).toBe(false)
  })
})

describe('API client', () => {
  it('surfaces the backend error_code on failure', async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse(400, { detail: 'x', error_code: 'ERR_PASSWORD_REUSED' }))
    const err = await authApi
      .confirmForcedPasswordChange({ change_token: 't', verification_code: '123456', new_password: 'Aa1!aaaa' })
      .catch((e: unknown) => e)
    expect(err).toBeInstanceOf(AuthApiError)
    expect((err as AuthApiError).code).toBe('ERR_PASSWORD_REUSED')
    expect(forcedChangeErrorKey(err)).toBe('reusedPassword')
  })

  it('posts the change token, never a password, to the request endpoint', async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse(200, { message: 'ok', email: 'a***@b.c', expires_in_minutes: 10 }))
    await authApi.requestForcedPasswordChange('tok')
    const [url, init] = fetchMock.mock.calls[0]
    expect(String(url)).toMatch(/\/auth\/password\/forced-change\/request$/)
    expect(JSON.parse(String(init?.body))).toEqual({ change_token: 'tok' })
  })

  it('maps unknown errors to a generic message', () => {
    expect(forcedChangeErrorKey(new Error('boom'))).toBe('genericError')
    expect(forcedChangeErrorKey(new AuthApiError('x', 401, 'ERR_PASSWORD_CHANGE_SESSION_EXPIRED'))).toBe('sessionExpired')
  })
})

describe('password rules', () => {
  it('match the backend character classes', () => {
    const ok = (p: string) => PASSWORD_RULES.every(r => r.test(p))
    expect(ok('Nuevo#Clave-2099')).toBe(true)
    expect(ok('short1!A')).toBe(true)
    expect(ok('alllowercase1!')).toBe(false)
    expect(ok('NoDigits!!')).toBe(false)
    expect(ok('NoSpecial123')).toBe(false)
    expect(ok('Sh0rt!')).toBe(false)
  })
})

describe('<ForcedPasswordChange />', () => {
  it('sends the code automatically and shows the masked e-mail', async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse(200, { message: 'ok', email: CHALLENGE.email, expires_in_minutes: 10 }))
    renderComponent()
    expect((await screen.findByText(/an\*\*\*@example\.com/)).isConnected).toBe(true)
    expect(fetchMock).toHaveBeenCalledTimes(1)
  })

  it('signs in after a successful change', async () => {
    const session = { access_token: 'a', refresh_token: 'r', token_type: 'bearer', expires_in: 3600, user: { id: '1' } }
    fetchMock
      .mockResolvedValueOnce(jsonResponse(200, { message: 'ok', email: CHALLENGE.email, expires_in_minutes: 10 }))
      .mockResolvedValueOnce(jsonResponse(200, session))
    const { onSuccess } = renderComponent()
    await screen.findByText(/an\*\*\*@example\.com/)

    fireEvent.change(screen.getByLabelText(fr.auth.forcedChange.code), { target: { value: '12a3456' } })
    fireEvent.change(screen.getByLabelText(fr.auth.forcedChange.newPassword), { target: { value: 'Nuevo#Clave-2099' } })
    fireEvent.change(screen.getByLabelText(fr.auth.forcedChange.confirmPassword), { target: { value: 'Nuevo#Clave-2099' } })
    fireEvent.click(screen.getByRole('button', { name: fr.auth.forcedChange.submit }))

    await waitFor(() => expect(onSuccess).toHaveBeenCalledWith(session))
    const body = JSON.parse(String(fetchMock.mock.calls[1][1]?.body))
    expect(body).toEqual({ change_token: CHALLENGE.change_token, verification_code: '123456', new_password: 'Nuevo#Clave-2099' })
  })

  it('blocks a mismatched confirmation client-side', async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse(200, { message: 'ok', email: CHALLENGE.email, expires_in_minutes: 10 }))
    renderComponent()
    await screen.findByText(/an\*\*\*@example\.com/)

    fireEvent.change(screen.getByLabelText(fr.auth.forcedChange.code), { target: { value: '123456' } })
    fireEvent.change(screen.getByLabelText(fr.auth.forcedChange.newPassword), { target: { value: 'Nuevo#Clave-2099' } })
    fireEvent.change(screen.getByLabelText(fr.auth.forcedChange.confirmPassword), { target: { value: 'Other#Clave-2099' } })
    fireEvent.click(screen.getByRole('button', { name: fr.auth.forcedChange.submit }))

    expect((await screen.findByText(fr.auth.forcedChange.mismatch)).isConnected).toBe(true)
    expect(fetchMock).toHaveBeenCalledTimes(1)
  })

  it('returns to the login form when the change session expired', async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse(401, { detail: 'x', error_code: 'ERR_PASSWORD_CHANGE_SESSION_EXPIRED' }))
    const { onCancel } = renderComponent()
    await waitFor(() => expect(onCancel).toHaveBeenCalledWith('expired'))
  })

  it('shows the re-use error from the server', async () => {
    fetchMock
      .mockResolvedValueOnce(jsonResponse(200, { message: 'ok', email: CHALLENGE.email, expires_in_minutes: 10 }))
      .mockResolvedValueOnce(jsonResponse(400, { detail: 'x', error_code: 'ERR_PASSWORD_REUSED' }))
    renderComponent()
    await screen.findByText(/an\*\*\*@example\.com/)

    fireEvent.change(screen.getByLabelText(fr.auth.forcedChange.code), { target: { value: '123456' } })
    fireEvent.change(screen.getByLabelText(fr.auth.forcedChange.newPassword), { target: { value: 'Nuevo#Clave-2099' } })
    fireEvent.change(screen.getByLabelText(fr.auth.forcedChange.confirmPassword), { target: { value: 'Nuevo#Clave-2099' } })
    fireEvent.click(screen.getByRole('button', { name: fr.auth.forcedChange.submit }))

    expect((await screen.findByRole('alert')).textContent).toContain(fr.auth.forcedChange.reusedPassword)
  })
})

describe('i18n', () => {
  it('has the same forced-change keys in es, fr and en', () => {
    for (const ns of ['forcedChange', 'forcedChangeAdmin'] as const) {
      const keys = Object.keys(fr.auth[ns]).sort()
      expect(Object.keys(es.auth[ns]).sort()).toEqual(keys)
      expect(Object.keys(en.auth[ns]).sort()).toEqual(keys)
    }
  })
})
