'use client'

/**
 * App-wide confirm / prompt dialogs (P8-6d), replacing window.confirm and
 * window.prompt: those block the page, cannot be styled or translated
 * (OK/Cancel follow the browser language), cannot validate the input and are
 * invisible to component tests.
 *
 *   const { confirm, prompt } = useDialogs()
 *   if (!(await confirm({ title: t('deleteConfirm'), destructive: true }))) return
 *   const reason = await prompt({ title: t('rejectReason'), minLength: 10, multiline: true })
 *   if (reason === null) return   // cancelled
 *
 * One dialog at a time: a new request cancels the one still open.
 */

import React, { createContext, useCallback, useContext, useMemo, useRef, useState } from 'react'
import { useTranslations } from 'next-intl'
import {
  AlertDialog,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from '@/components/ui/alert-dialog'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Textarea } from '@/components/ui/textarea'

export interface ConfirmOptions {
  title: string
  description?: string
  confirmLabel?: string
  cancelLabel?: string
  /** Red confirm button, for deletions and other irreversible actions. */
  destructive?: boolean
}

export interface PromptOptions extends ConfirmOptions {
  label?: string
  placeholder?: string
  defaultValue?: string
  multiline?: boolean
  /** Empty answers are refused unless this is false. */
  required?: boolean
  minLength?: number
  maxLength?: number
  inputType?: 'text' | 'url'
}

export interface Dialogs {
  confirm: (options: ConfirmOptions) => Promise<boolean>
  /** The trimmed answer, or null when cancelled. */
  prompt: (options: PromptOptions) => Promise<string | null>
}

type Pending =
  | { kind: 'confirm'; options: ConfirmOptions; resolve: (v: boolean) => void }
  | { kind: 'prompt'; options: PromptOptions; resolve: (v: string | null) => void }

const DialogsContext = createContext<Dialogs | null>(null)

/** Why the answer is refused, or null when it is acceptable. */
export function promptError(
  value: string,
  { required = true, minLength, maxLength }: Pick<PromptOptions, 'required' | 'minLength' | 'maxLength'>,
): 'required' | 'tooShort' | 'tooLong' | null {
  const v = value.trim()
  if (!v) return required ? 'required' : null
  if (minLength && v.length < minLength) return 'tooShort'
  if (maxLength && v.length > maxLength) return 'tooLong'
  return null
}

export function DialogProvider({ children }: { children: React.ReactNode }) {
  const t = useTranslations('common.dialogs')
  const [pending, setPending] = useState<Pending | null>(null)
  const [value, setValue] = useState('')
  const [touched, setTouched] = useState(false)
  const pendingRef = useRef<Pending | null>(null)

  const settle = useCallback((answer: boolean | string | null) => {
    const current = pendingRef.current
    pendingRef.current = null
    setPending(null)
    if (!current) return
    if (current.kind === 'confirm') current.resolve(answer === true)
    else current.resolve(typeof answer === 'string' ? answer : null)
  }, [])

  const open = useCallback((next: Pending) => {
    // A request while another is open cancels the older one.
    if (pendingRef.current) settle(null)
    pendingRef.current = next
    setValue(next.kind === 'prompt' ? next.options.defaultValue ?? '' : '')
    setTouched(false)
    setPending(next)
  }, [settle])

  const dialogs = useMemo<Dialogs>(() => ({
    confirm: (options) => new Promise<boolean>((resolve) => open({ kind: 'confirm', options, resolve })),
    prompt: (options) => new Promise<string | null>((resolve) => open({ kind: 'prompt', options, resolve })),
  }), [open])

  const options = pending?.options
  const isPrompt = pending?.kind === 'prompt'
  const promptOptions = isPrompt ? (pending.options as PromptOptions) : null
  const error = promptOptions ? promptError(value, promptOptions) : null

  const submit = () => {
    if (!pending) return
    if (pending.kind === 'confirm') return settle(true)
    setTouched(true)
    if (!error) settle(value.trim())
  }

  return (
    <DialogsContext.Provider value={dialogs}>
      {children}
      <AlertDialog open={pending !== null} onOpenChange={(isOpen) => { if (!isOpen) settle(null) }}>
        <AlertDialogContent>
          <form
            onSubmit={(e) => { e.preventDefault(); submit() }}
            className="space-y-4"
            noValidate
          >
            <AlertDialogHeader>
              <AlertDialogTitle>{options?.title}</AlertDialogTitle>
              {/* Always described (Radix a11y contract): the title, for screen readers only, when no description is given. */}
              <AlertDialogDescription className={options?.description ? undefined : 'sr-only'}>
                {options?.description ?? options?.title}
              </AlertDialogDescription>
            </AlertDialogHeader>
            {promptOptions && (
              <div className="space-y-1.5">
                {promptOptions.label && <Label htmlFor="app-prompt-input">{promptOptions.label}</Label>}
                {promptOptions.multiline ? (
                  <Textarea
                    id="app-prompt-input"
                    autoFocus
                    rows={3}
                    value={value}
                    placeholder={promptOptions.placeholder}
                    maxLength={promptOptions.maxLength}
                    aria-label={promptOptions.label ?? promptOptions.title}
                    aria-invalid={touched && !!error}
                    onChange={(e) => setValue(e.target.value)}
                  />
                ) : (
                  <Input
                    id="app-prompt-input"
                    autoFocus
                    type={promptOptions.inputType ?? 'text'}
                    value={value}
                    placeholder={promptOptions.placeholder}
                    maxLength={promptOptions.maxLength}
                    aria-label={promptOptions.label ?? promptOptions.title}
                    aria-invalid={touched && !!error}
                    onChange={(e) => setValue(e.target.value)}
                  />
                )}
                <div className="flex justify-between text-xs text-muted-foreground">
                  <span role="alert" className="text-destructive">
                    {touched && error === 'required' && t('required')}
                    {touched && error === 'tooShort' && t('tooShort', { min: promptOptions.minLength ?? 0 })}
                    {touched && error === 'tooLong' && t('tooLong', { max: promptOptions.maxLength ?? 0 })}
                  </span>
                  {promptOptions.minLength ? (
                    <span>{t('charCount', { count: value.trim().length, min: promptOptions.minLength })}</span>
                  ) : null}
                </div>
              </div>
            )}
            <AlertDialogFooter>
              <AlertDialogCancel type="button">{options?.cancelLabel ?? t('cancel')}</AlertDialogCancel>
              <Button type="submit" variant={options?.destructive ? 'destructive' : 'default'}>
                {options?.confirmLabel ?? t('confirm')}
              </Button>
            </AlertDialogFooter>
          </form>
        </AlertDialogContent>
      </AlertDialog>
    </DialogsContext.Provider>
  )
}

export function useDialogs(): Dialogs {
  const ctx = useContext(DialogsContext)
  if (!ctx) throw new Error('useDialogs must be used inside <DialogProvider>')
  return ctx
}
