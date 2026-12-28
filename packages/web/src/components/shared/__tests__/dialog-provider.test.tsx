/**
 * P8-6d — app-wide confirm / prompt dialogs replacing window.confirm/prompt.
 */
import { describe, it, expect, jest } from '@jest/globals'
import React from 'react'
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { NextIntlClientProvider } from 'next-intl'
import type { AbstractIntlMessages } from 'next-intl'
import fr from '../../../../messages/fr.json'
import { DialogProvider, promptError, useDialogs, type Dialogs } from '../DialogProvider'

function setup() {
  const api: { current: Dialogs | null } = { current: null }
  function Capture() {
    api.current = useDialogs()
    return null
  }
  render(
    <NextIntlClientProvider locale="fr" messages={fr as unknown as AbstractIntlMessages}>
      <DialogProvider>
        <Capture />
      </DialogProvider>
    </NextIntlClientProvider>,
  )
  return () => api.current as Dialogs
}

describe('promptError', () => {
  it('refuses empty answers unless optional, then checks the length on the trimmed value', () => {
    expect(promptError('   ', {})).toBe('required')
    expect(promptError('', { required: false })).toBeNull()
    expect(promptError(' abcd ', { minLength: 5 })).toBe('tooShort')
    expect(promptError('abcde', { minLength: 5 })).toBeNull()
    expect(promptError('abcdef', { maxLength: 5 })).toBe('tooLong')
  })
})

describe('DialogProvider', () => {
  it('confirm resolves true on the confirm button', async () => {
    const dialogs = setup()
    let answer: Promise<boolean>
    act(() => { answer = dialogs().confirm({ title: 'Supprimer ?', destructive: true }) })
    expect(await screen.findByRole('alertdialog', { name: 'Supprimer ?' })).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Confirmer' }))
    await expect(answer!).resolves.toBe(true)
    await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull())
  })

  it('confirm resolves false on cancel (translated default labels)', async () => {
    const dialogs = setup()
    let answer: Promise<boolean>
    act(() => { answer = dialogs().confirm({ title: 'Traiter ?' }) })
    fireEvent.click(await screen.findByRole('button', { name: 'Annuler' }))
    await expect(answer!).resolves.toBe(false)
  })

  it('prompt enforces the minimum length, then returns the trimmed answer', async () => {
    const dialogs = setup()
    let answer: Promise<string | null>
    act(() => { answer = dialogs().prompt({ title: 'Escalader', label: 'Motif', minLength: 10, confirmLabel: 'Envoyer' }) })
    const input = await screen.findByLabelText('Motif')
    fireEvent.change(input, { target: { value: 'court' } })
    fireEvent.click(screen.getByRole('button', { name: 'Envoyer' }))
    expect(await screen.findByText('Au moins 10 caractères')).toBeTruthy()
    expect(screen.getByRole('alertdialog', { name: 'Escalader' })).toBeTruthy() // still open
    fireEvent.change(input, { target: { value: '  dossier incomplet  ' } })
    fireEvent.click(screen.getByRole('button', { name: 'Envoyer' }))
    await expect(answer!).resolves.toBe('dossier incomplet')
  })

  it('prompt resolves null on cancel, even with text typed', async () => {
    const dialogs = setup()
    let answer: Promise<string | null>
    act(() => { answer = dialogs().prompt({ title: 'Rejeter', label: 'Motif' }) })
    fireEvent.change(await screen.findByLabelText('Motif'), { target: { value: 'quelque chose' } })
    fireEvent.click(screen.getByRole('button', { name: 'Annuler' }))
    await expect(answer!).resolves.toBeNull()
  })

  it('an optional prompt accepts an empty answer and pre-fills the default value', async () => {
    const dialogs = setup()
    let answer: Promise<string | null>
    act(() => { answer = dialogs().prompt({ title: 'Lien', label: 'Adresse', required: false, defaultValue: 'https://a.gq' }) })
    const input = (await screen.findByLabelText('Adresse')) as HTMLInputElement
    expect(input.value).toBe('https://a.gq')
    fireEvent.change(input, { target: { value: '' } })
    fireEvent.click(screen.getByRole('button', { name: 'Confirmer' }))
    await expect(answer!).resolves.toBe('')
  })

  it('a new request cancels the one still open', async () => {
    const dialogs = setup()
    let first: Promise<boolean>
    let second: Promise<boolean>
    act(() => { first = dialogs().confirm({ title: 'Premier' }) })
    await screen.findByRole('alertdialog', { name: 'Premier' })
    act(() => { second = dialogs().confirm({ title: 'Second' }) })
    await expect(first!).resolves.toBe(false)
    expect(await screen.findByRole('alertdialog', { name: 'Second' })).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Confirmer' }))
    await expect(second!).resolves.toBe(true)
  })

  it('useDialogs outside the provider fails loudly', () => {
    function Orphan() { useDialogs(); return null }
    const spy = jest.spyOn(console, 'error').mockImplementation(() => {})
    expect(() => render(<Orphan />)).toThrow('useDialogs must be used inside <DialogProvider>')
    spy.mockRestore()
  })
})
