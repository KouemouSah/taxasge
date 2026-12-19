'use client'

/**
 * InspectionReasonAction — confirm dialog + reason field for the two
 * irreversible field actions added in M2:
 *   - kind="cancel": POST /inspections/{id}/cancel (agent owner or supervisor)
 *   - kind="lift":   POST /inspections/{id}/seal/lift (supervisor)
 *
 * The server decides whether the reason is mandatory (supervisor / after a
 * formal notice / unsettled debt) and answers a localized business error
 * (REASON_REQUIRED, SEAL_LIFT_REASON_REQUIRED, ...) shown inline.
 */

import { useState } from 'react'
import { useLocale, useTranslations } from 'next-intl'
import { LockOpen, XCircle } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Label } from '@/components/ui/label'
import { Textarea } from '@/components/ui/textarea'
import {
  Dialog, DialogContent, DialogDescription, DialogFooter,
  DialogHeader, DialogTitle,
} from '@/components/ui/dialog'
import { useToast } from '@/hooks/use-toast'
import { extractApiError } from '@/core/api/errors'
import { inspectionApi } from '@/modules/inspections/services/api'
import type { Inspection } from '@/modules/inspections/types'

interface Props {
  kind: 'cancel' | 'lift'
  inspectionId: string
  onDone: (updated: Inspection) => void
  className?: string
}

export function InspectionReasonAction({ kind, inspectionId, onDone, className }: Props) {
  const t = useTranslations('inspection')
  const locale = useLocale() as 'es' | 'fr' | 'en'
  const { toast } = useToast()
  const [open, setOpen] = useState(false)
  const [reason, setReason] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)

  const ns = kind === 'cancel' ? 'cancelInspection' : 'sealLift'
  const Icon = kind === 'cancel' ? XCircle : LockOpen

  const submit = async () => {
    setBusy(true)
    setError('')
    try {
      const trimmed = reason.trim() || undefined
      const updated = kind === 'cancel'
        ? await inspectionApi.cancel(inspectionId, trimmed)
        : await inspectionApi.liftSeal(inspectionId, trimmed)
      toast({ title: t(`${ns}.done`) })
      setOpen(false)
      setReason('')
      onDone(updated)
    } catch (err: unknown) {
      setError(extractApiError(err, locale).message)
    } finally {
      setBusy(false)
    }
  }

  return (
    <>
      <Button
        variant={kind === 'cancel' ? 'outline' : 'default'}
        size="sm"
        className={`gap-1 min-h-[44px] ${className ?? ''}`}
        onClick={() => setOpen(true)}
      >
        <Icon className="h-4 w-4" aria-hidden="true" /> {t(`${ns}.action`)}
      </Button>
      <Dialog open={open} onOpenChange={setOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t(`${ns}.action`)}</DialogTitle>
            <DialogDescription>
              {kind === 'cancel' ? t('cancelInspection.confirm') : t('sealLift.hint')}
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-1.5">
            <Label htmlFor={`reason-${kind}`}>{t(`${ns}.reason`)}</Label>
            <Textarea
              id={`reason-${kind}`}
              value={reason}
              onChange={e => setReason(e.target.value)}
              maxLength={kind === 'cancel' ? 500 : 1000}
              className="min-h-[80px]"
            />
            {error ? <p role="alert" className="text-sm text-destructive">{error}</p> : null}
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setOpen(false)} disabled={busy}>
              {t('common.cancel')}
            </Button>
            <Button
              variant={kind === 'cancel' ? 'destructive' : 'default'}
              onClick={submit}
              disabled={busy}
            >
              {busy ? t('common.loading') : t(`${ns}.action`)}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  )
}

/** Status banners shared by the agent and supervisor inspection pages. */
export function InspectionLifecycleBanners({ inspection }: { inspection: Inspection }) {
  const t = useTranslations('inspection')
  if (inspection.status === 'cancelled') {
    const auto = inspection.cancellation_reason === 'stale_auto'
    return (
      <div role="status" className="rounded-md border border-destructive/40 bg-destructive/5 p-3 text-sm">
        <p className="font-medium text-destructive">
          {auto ? t('cancelInspection.staleAuto') : t('cancelInspection.cancelledBanner')}
        </p>
        {!auto && inspection.cancellation_reason ? (
          <p className="text-muted-foreground">{inspection.cancellation_reason}</p>
        ) : null}
      </div>
    )
  }
  if (inspection.seal_lifted_at) {
    return (
      <div role="status" className="rounded-md border p-3 text-sm">
        <p className="font-medium">
          {t('sealLift.liftedBanner', { date: new Date(inspection.seal_lifted_at).toLocaleString() })}
        </p>
        {inspection.seal_lift_reason ? (
          <p className="text-muted-foreground">{inspection.seal_lift_reason}</p>
        ) : null}
      </div>
    )
  }
  if (inspection.stale_flagged_at && inspection.status === 'in_progress') {
    return (
      <div role="status" className="rounded-md border border-destructive/40 p-3 text-sm font-medium text-destructive">
        {t('cancelInspection.staleFlagged')}
      </div>
    )
  }
  return null
}
