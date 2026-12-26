'use client'

/**
 * Auto Assignment Page
 * Dispatch one service request to the best agent (entity rules first, then
 * multi-criteria scoring) - the same dispatch as on submission.
 *
 * The backend derives the entity and the site from the service request: the
 * only input is the request id. A 409 means no agent is available or the
 * request is not waiting for an agent (already assigned, escalated, closed).
 *
 * @route /[locale]/dashboard/admin/assignments/new/auto
 */

import { useState } from 'react'
import { useRouter } from 'next/navigation'
import { useLocale, useTranslations } from 'next-intl'
import Link from 'next/link'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert'
import { AlertCircle, ArrowLeft, Loader2, Zap, FileText, Info } from 'lucide-react'
import { toast } from 'sonner'
import { useAutoAssignment } from '@/modules/assignments-admin'
import { getApiErrorInfo, getApiErrorMessage } from '@/core/api/errors'

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

export default function AutoAssignmentPage() {
  const router = useRouter()
  const locale = useLocale()
  const t = useTranslations('admin.assignments')
  const tCommon = useTranslations('common')

  const [requestId, setRequestId] = useState('')
  const [failure, setFailure] = useState<{ title: string; detail: string } | null>(null)
  const autoAssign = useAutoAssignment()

  const trimmedId = requestId.trim()
  const isValidId = UUID_RE.test(trimmedId)
  const showInvalid = trimmedId.length > 0 && !isValidId

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!isValidId) return
    setFailure(null)
    try {
      const created = await autoAssign.mutateAsync({ item_id: trimmedId })
      toast.success(t('autoAssignmentSuccess', { agent: created.agent_name || t('agent') }))
      router.push(`/${locale}/dashboard/admin/assignments/${created.id}`)
    } catch (err) {
      const { status } = getApiErrorInfo(err)
      setFailure(
        status === 409
          ? { title: t('autoAssignConflictTitle'), detail: t('autoAssignConflictDetail') }
          : { title: t('autoAssignFailed'), detail: getApiErrorMessage(err, t('actionFailed')) }
      )
    }
  }

  return (
    <div className="space-y-6 max-w-2xl mx-auto">
      {/* Header */}
      <div className="flex items-center gap-4">
        <Link href={`/${locale}/dashboard/admin/assignments`}>
          <Button variant="ghost" size="icon">
            <ArrowLeft className="h-4 w-4" />
          </Button>
        </Link>
        <div>
          <h1 className="text-2xl font-bold">{t('autoAssignment')}</h1>
          <p className="text-muted-foreground">{t('autoAssignmentDescription')}</p>
        </div>
      </div>

      {/* Info Card */}
      <Card className="border-blue-200 bg-blue-50/50">
        <CardContent className="pt-6">
          <div className="flex gap-3">
            <Info className="h-5 w-5 text-blue-500 flex-shrink-0 mt-0.5" />
            <div className="text-sm text-blue-800">
              <p className="font-medium mb-1">{t('howAutoAssignmentWorks')}</p>
              <ul className="list-disc list-inside space-y-1 text-blue-700">
                <li>{t('autoFeature1')}</li>
                <li>{t('autoFeature2')}</li>
                <li>{t('autoFeature3')}</li>
                <li>{t('autoFeature4')}</li>
              </ul>
            </div>
          </div>
        </CardContent>
      </Card>

      {/* Form */}
      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-2">
            <FileText className="h-5 w-5" />
            {t('itemDetails')}
          </CardTitle>
          <CardDescription>{t('selectItemForAutoAssign')}</CardDescription>
        </CardHeader>
        <CardContent>
          <form onSubmit={handleSubmit} className="space-y-6">
            <div className="space-y-2">
              <Label htmlFor="requestId">{t('itemId')} *</Label>
              <Input
                id="requestId"
                placeholder={t('enterItemId')}
                value={requestId}
                onChange={(e) => {
                  setRequestId(e.target.value)
                  setFailure(null)
                }}
                aria-invalid={showInvalid}
                autoComplete="off"
                className="font-mono"
              />
              <p className={`text-xs ${showInvalid ? 'text-destructive' : 'text-muted-foreground'}`}>
                {showInvalid ? t('invalidUuid') : t('itemIdHelp')}
              </p>
            </div>

            {failure && (
              <Alert variant="destructive">
                <AlertCircle className="h-4 w-4" />
                <AlertTitle>{failure.title}</AlertTitle>
                <AlertDescription>{failure.detail}</AlertDescription>
              </Alert>
            )}

            <div className="flex justify-between pt-4">
              <Link href={`/${locale}/dashboard/admin/assignments`}>
                <Button type="button" variant="outline">
                  {tCommon('cancel')}
                </Button>
              </Link>
              <Button type="submit" disabled={autoAssign.isPending || !isValidId}>
                {autoAssign.isPending ? (
                  <Loader2 className="mr-2 h-4 w-4 animate-spin" />
                ) : (
                  <Zap className="mr-2 h-4 w-4" />
                )}
                {t('runAutoAssignment')}
              </Button>
            </div>
          </form>
        </CardContent>
      </Card>
    </div>
  )
}
