'use client'

/**
 * Field evidence viewer (M3) for the supervisor inspection detail.
 *
 * Shows the append-only ledger: photos (thumbnail, SHA-256 of the stored
 * copy, server reception time, device time, EXIF distance), the signature
 * file hash, and the off-site flag with its review / company position reset
 * actions. URLs are short-lived signed URLs generated at read time.
 */

import { useState } from 'react'
import { useLocale, useTranslations } from 'next-intl'
import { Camera, MapPinOff, PenLine, ShieldCheck } from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import { Label } from '@/components/ui/label'
import { Textarea } from '@/components/ui/textarea'
import {
  Dialog, DialogContent, DialogDescription, DialogFooter,
  DialogHeader, DialogTitle,
} from '@/components/ui/dialog'
import { useToast } from '@/hooks/use-toast'
import { extractApiError } from '@/core/api/errors'
import { inspectionApi } from '@/modules/inspections/services/api'
import type { EvidenceItem, Inspection } from '@/modules/inspections/types'

const MIN_REASON = 10

export function shortHash(hash: string | null | undefined): string {
  return hash ? `${hash.slice(0, 12)}…${hash.slice(-6)}` : '—'
}

type ActionKind = 'review' | 'reset'

interface ReasonDialogProps {
  kind: ActionKind
  inspection: Inspection
  onDone: () => void
}

/** Justified supervisor action: off-site review note or position reset reason. */
export function EvidenceReasonAction({ kind, inspection, onDone }: ReasonDialogProps) {
  const t = useTranslations('inspection.evidence')
  const tc = useTranslations('inspection.common')
  const locale = useLocale() as 'es' | 'fr' | 'en'
  const { toast } = useToast()
  const [open, setOpen] = useState(false)
  const [text, setText] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)

  const submit = async () => {
    if (text.trim().length < MIN_REASON) {
      setError(t('reasonTooShort', { min: MIN_REASON }))
      return
    }
    setBusy(true)
    setError('')
    try {
      if (kind === 'review') await inspectionApi.reviewOffSite(inspection.id, text.trim())
      else await inspectionApi.resetCompanyLocation(inspection.company_id, text.trim())
      toast({ title: t(kind === 'review' ? 'reviewDone' : 'resetDone') })
      setOpen(false)
      setText('')
      onDone()
    } catch (err) {
      setError(extractApiError(err, locale).message)
    } finally {
      setBusy(false)
    }
  }

  return (
    <>
      <Button
        size="sm"
        variant={kind === 'review' ? 'default' : 'outline'}
        className="min-h-[44px]"
        onClick={() => setOpen(true)}
      >
        {t(kind === 'review' ? 'reviewAction' : 'resetAction')}
      </Button>
      <Dialog open={open} onOpenChange={setOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t(kind === 'review' ? 'reviewAction' : 'resetAction')}</DialogTitle>
            <DialogDescription>{t(kind === 'review' ? 'reviewHint' : 'resetHint')}</DialogDescription>
          </DialogHeader>
          <div className="space-y-1.5">
            <Label htmlFor={`evidence-${kind}`}>{t('reason')}</Label>
            <Textarea
              id={`evidence-${kind}`}
              value={text}
              onChange={e => setText(e.target.value)}
              maxLength={1000}
              className="min-h-[80px]"
            />
            {error ? <p role="alert" className="text-sm text-destructive">{error}</p> : null}
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setOpen(false)} disabled={busy}>
              {tc('cancel')}
            </Button>
            <Button onClick={submit} disabled={busy}>
              {busy ? tc('loading') : t(kind === 'review' ? 'reviewAction' : 'resetAction')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  )
}

function EvidenceRow({ item, fmt }: { item: EvidenceItem; fmt: (d: string | null) => string }) {
  const t = useTranslations('inspection.evidence')
  return (
    <li className="flex gap-2 rounded-md border p-2">
      {item.kind === 'photo' && item.url ? (
        <a href={item.url} target="_blank" rel="noopener noreferrer" className="shrink-0">
          <img src={item.url} alt={t('photoAlt')} className="h-14 w-14 rounded object-cover" />
        </a>
      ) : (
        <span className="flex h-14 w-14 shrink-0 items-center justify-center rounded bg-muted">
          {item.kind === 'photo'
            ? <Camera className="h-5 w-5 text-muted-foreground" aria-hidden="true" />
            : <PenLine className="h-5 w-5 text-muted-foreground" aria-hidden="true" />}
        </span>
      )}
      <div className="min-w-0 text-xs">
        <p className="font-mono" title={item.sha256}>SHA-256 {shortHash(item.sha256)}</p>
        <p className="text-muted-foreground">{t('received')}: {fmt(item.server_received_at)}</p>
        {item.device_captured_at ? (
          <p className="text-muted-foreground">{t('device')}: {fmt(item.device_captured_at)}</p>
        ) : null}
        {item.exif_distance_m != null ? (
          <p className="text-muted-foreground">
            {t('exifDistance', { distance: Math.round(item.exif_distance_m) })}
          </p>
        ) : null}
      </div>
    </li>
  )
}

export function InspectionEvidencePanel({ inspection, onChanged }: { inspection: Inspection; onChanged: () => void }) {
  const t = useTranslations('inspection.evidence')
  const locale = useLocale() as 'es' | 'fr' | 'en'
  const fmt = (d: string | null) => (d ? new Date(d).toLocaleString(locale) : '—')
  const evidence = inspection.evidence ?? []
  const photos = evidence.filter(e => e.kind === 'photo')
  const signature = evidence.find(e => e.kind === 'signature')

  return (
    <Card>
      <CardHeader className="pb-2">
        <CardTitle className="flex items-center gap-2 text-sm">
          <ShieldCheck className="h-4 w-4" aria-hidden="true" />
          {t('title')} ({photos.length})
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-3">
        {inspection.off_site ? (
          <div role="status" className="space-y-2 rounded-md border border-destructive/40 bg-destructive/5 p-2 text-xs">
            <p className="flex items-center gap-1 font-medium text-destructive">
              <MapPinOff className="h-4 w-4" aria-hidden="true" />
              {t('offSite', { distance: Math.round(Number(inspection.distance_m ?? 0)) })}
            </p>
            {inspection.off_site_reviewed_at ? (
              <p className="text-muted-foreground">
                {t('reviewedOn', { date: fmt(inspection.off_site_reviewed_at) })} — {inspection.off_site_review_note}
              </p>
            ) : (
              <div className="flex flex-wrap gap-2">
                <EvidenceReasonAction kind="review" inspection={inspection} onDone={onChanged} />
                <EvidenceReasonAction kind="reset" inspection={inspection} onDone={onChanged} />
              </div>
            )}
          </div>
        ) : inspection.distance_m != null ? (
          <Badge variant="secondary">{t('distance', { distance: Math.round(Number(inspection.distance_m)) })}</Badge>
        ) : null}

        {photos.length === 0 ? (
          <p className="text-xs italic text-muted-foreground">{t('noPhotos')}</p>
        ) : (
          <ul className="space-y-2">
            {photos.map(p => <EvidenceRow key={p.id} item={p} fmt={fmt} />)}
          </ul>
        )}

        {signature ? (
          <div className="text-xs">
            <p className="font-medium">{t('signature')}</p>
            <EvidenceRow item={signature} fmt={fmt} />
          </div>
        ) : null}
        <p className="text-[11px] text-muted-foreground">{t('ledgerHint')}</p>
      </CardContent>
    </Card>
  )
}
