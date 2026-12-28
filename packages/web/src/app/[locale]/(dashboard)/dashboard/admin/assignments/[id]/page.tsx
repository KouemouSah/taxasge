'use client'

/**
 * Assignment Detail Page — Compact single-viewport layout
 *
 * @route /[locale]/dashboard/admin/assignments/[id]
 * @date 2026-02-27
 *
 * Redesigned: no scrolling on 1080p, actions in header,
 * agent names from JOINs, conditional Performance section.
 * All labels from i18n (no hardcoded language strings).
 *
 * Supervisor actions on an OPEN assignment only: reassign, edit, cancel
 * (confirmed; the service request goes back to automatic dispatch).
 * Starting and completing belong to the assigned agent's workflow screens.
 */

import { useState } from 'react'

import { useParams, useRouter } from 'next/navigation'
import { useLocale, useTranslations } from 'next-intl'
import Link from 'next/link'
import { format, formatDistanceToNow } from 'date-fns'
import { es, fr, enUS } from 'date-fns/locale'
import {
  Card,
  CardContent,
} from '@/components/ui/card'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from '@/components/ui/alert-dialog'
import {
  Loader2,
  AlertCircle,
  ArrowLeft,
  ChevronLeft,
  ChevronRight,
  Pencil,
  ArrowRightLeft,
  Play,
  CheckCircle2,
  XCircle,
  Clock,
  User,
  FileText,
  Calendar,
  Target,
  Ban,
  Eye,
} from 'lucide-react'
import { toast } from 'sonner'
import {
  useAssignment,
  useAssignments,
  useCancelAssignment,
  isOpenAssignment,
} from '@/modules/assignments-admin'
import type { AssignmentStatus, PriorityLevel } from '@/modules/assignments-admin'
import { getApiErrorMessage } from '@/core/api/errors'

// Status configuration — labels are i18n keys, used as fallback only
const statusConfig: Record<AssignmentStatus, { color: string; icon: typeof Clock }> = {
  assigned: { color: 'bg-blue-100 text-blue-800', icon: Clock },
  in_progress: { color: 'bg-yellow-100 text-yellow-800', icon: Play },
  pending_review: { color: 'bg-purple-100 text-purple-800', icon: Eye },
  completed: { color: 'bg-green-100 text-green-800', icon: CheckCircle2 },
  reassigned: { color: 'bg-orange-100 text-orange-800', icon: ArrowRightLeft },
  cancelled: { color: 'bg-gray-100 text-gray-800', icon: XCircle },
  rejected: { color: 'bg-red-100 text-red-800', icon: Ban },
}

function getPriorityKey(level: PriorityLevel): string {
  if (level <= 3) return 'low'
  if (level <= 6) return 'medium'
  if (level <= 8) return 'high'
  return 'urgent'
}

function getPriorityColor(level: PriorityLevel): string {
  if (level <= 3) return 'bg-slate-100 text-slate-600'
  if (level <= 6) return 'bg-blue-100 text-blue-600'
  if (level <= 8) return 'bg-orange-100 text-orange-600'
  return 'bg-red-100 text-red-600'
}

/** Compact key-value row — hidden when children are falsy */
function InfoRow({ label, children, mono }: { label: string; children: React.ReactNode; mono?: boolean }) {
  if (!children) return null
  return (
    <div className="flex items-baseline justify-between gap-2 py-1">
      <span className="text-xs text-muted-foreground shrink-0">{label}</span>
      <span className={`text-sm text-right ${mono ? 'font-mono text-xs' : ''}`}>{children}</span>
    </div>
  )
}

export default function AssignmentDetailPage() {
  const params = useParams()
  const router = useRouter()
  const locale = useLocale()
  const t = useTranslations('admin.assignments')
  const tCommon = useTranslations('common')

  const assignmentId = params.id as string
  const dateLocale = locale === 'es' ? es : locale === 'fr' ? fr : enUS

  // Fetch current assignment
  const { data: assignment, isLoading, error, refetch } = useAssignment(assignmentId)

  // Fetch assignments for navigation
  const { data: allAssignments = [] } = useAssignments({ limit: 100 })

  const cancelMutation = useCancelAssignment()
  const [cancelDialogOpen, setCancelDialogOpen] = useState(false)

  // Find current index and prev/next
  const currentIndex = allAssignments.findIndex((a) => a.id === assignmentId)
  const prevAssignment = currentIndex > 0 ? allAssignments[currentIndex - 1] : null
  const nextAssignment = currentIndex < allAssignments.length - 1 ? allAssignments[currentIndex + 1] : null

  // Cancel (confirmed): the service request goes back to automatic dispatch
  const handleCancel = async () => {
    setCancelDialogOpen(false)
    try {
      await cancelMutation.mutateAsync(assignmentId)
      toast.success(t('cancelSuccess'))
      refetch()
    } catch (err) {
      toast.error(getApiErrorMessage(err, t('actionFailed')))
    }
  }

  // Format date helper — short format for compact layout
  const fmtDate = (dateString?: string | null) => {
    if (!dateString) return null
    try {
      return format(new Date(dateString), 'dd/MM/yyyy HH:mm', { locale: dateLocale })
    } catch {
      return dateString
    }
  }

  const fmtRelative = (dateString?: string | null) => {
    if (!dateString) return null
    try {
      return formatDistanceToNow(new Date(dateString), { addSuffix: true, locale: dateLocale })
    } catch {
      return dateString
    }
  }

  // Loading
  if (isLoading) {
    return (
      <div className="flex items-center justify-center h-64">
        <Loader2 className="h-8 w-8 animate-spin text-muted-foreground" />
      </div>
    )
  }

  // Error
  if (error || !assignment) {
    return (
      <div className="space-y-4">
        <div className="flex items-center gap-4">
          <Link href={`/${locale}/dashboard/admin/assignments`}>
            <Button variant="ghost" size="icon">
              <ArrowLeft className="h-4 w-4" />
            </Button>
          </Link>
          <h1 className="text-xl font-bold">{t('title')}</h1>
        </div>
        <Card className="border-destructive">
          <CardContent className="pt-6">
            <div className="flex items-center gap-2 text-destructive">
              <AlertCircle className="h-5 w-5" />
              <span>{error ? getApiErrorMessage(error, t('notFound')) : t('notFound')}</span>
            </div>
            <Button variant="outline" className="mt-4" onClick={() => router.back()}>
              {tCommon('back')}
            </Button>
          </CardContent>
        </Card>
      </div>
    )
  }

  const statusInfo = statusConfig[assignment.status]
  const StatusIcon = statusInfo.icon
  const priorityKey = getPriorityKey(assignment.priority_level)

  // The backend only reassigns, cancels and edits open assignments
  const isOpen = isOpenAssignment(assignment.status)

  // Show Performance card only when there's meaningful data (not just a rule UUID)
  const hasPerformance =
    (assignment.processing_duration_hours != null) ||
    (assignment.quality_score != null) ||
    (assignment.auto_assignment_score != null) ||
    !!assignment.validation_status

  return (
    <div className="space-y-4">
      {/* Header: Back + Title + Status + Actions + Navigation */}
      <div className="flex items-center justify-between gap-4">
        <div className="flex items-center gap-3 min-w-0">
          <Link href={`/${locale}/dashboard/admin/assignments`}>
            <Button variant="ghost" size="icon" className="shrink-0">
              <ArrowLeft className="h-4 w-4" />
            </Button>
          </Link>
          <div className="min-w-0">
            <div className="flex items-center gap-2">
              <h1 className="text-lg font-bold truncate">{t('detail')}</h1>
              <Badge className={`gap-1 shrink-0 ${statusInfo.color}`}>
                <StatusIcon className="h-3 w-3" />
                {t(`statuses.${assignment.status}`)}
              </Badge>
              <Badge className={`shrink-0 ${getPriorityColor(assignment.priority_level)}`}>
                P{assignment.priority_level}
              </Badge>
            </div>
            <p className="text-xs text-muted-foreground font-mono truncate">{assignmentId}</p>
          </div>
        </div>

        <div className="flex items-center gap-2 shrink-0">
          {/* Quick Actions (open assignments only) */}
          {isOpen && (
            <Link href={`/${locale}/dashboard/admin/assignments/${assignmentId}/reassign`}>
              <Button size="sm" variant="outline">
                <ArrowRightLeft className="mr-1 h-3 w-3" />
                {t('reassign')}
              </Button>
            </Link>
          )}
          {isOpen && (
            <Link href={`/${locale}/dashboard/admin/assignments/${assignmentId}/edit`}>
              <Button size="sm" variant="outline">
                <Pencil className="mr-1 h-3 w-3" />
                {tCommon('edit')}
              </Button>
            </Link>
          )}
          {isOpen && (
            <Button size="sm" onClick={() => setCancelDialogOpen(true)} disabled={cancelMutation.isPending} variant="destructive">
              {cancelMutation.isPending ? <Loader2 className="mr-1 h-3 w-3 animate-spin" /> : <XCircle className="mr-1 h-3 w-3" />}
              {t('cancel')}
            </Button>
          )}

          {/* Separator + Nav */}
          <div className="h-6 w-px bg-border mx-1" />
          <span className="text-xs text-muted-foreground">
            {currentIndex + 1}/{allAssignments.length}
          </span>
          <Button
            variant="outline"
            size="icon"
            className="h-7 w-7"
            disabled={!prevAssignment}
            onClick={() => prevAssignment && router.push(`/${locale}/dashboard/admin/assignments/${prevAssignment.id}`)}
          >
            <ChevronLeft className="h-3 w-3" />
          </Button>
          <Button
            variant="outline"
            size="icon"
            className="h-7 w-7"
            disabled={!nextAssignment}
            onClick={() => nextAssignment && router.push(`/${locale}/dashboard/admin/assignments/${nextAssignment.id}`)}
          >
            <ChevronRight className="h-3 w-3" />
          </Button>
        </div>
      </div>

      {/* Main content: 3-column compact layout */}
      <div className="grid gap-4 md:grid-cols-3">
        {/* Column 1: Item + Method */}
        <Card>
          <CardContent className="pt-4 pb-3 px-4 space-y-0.5">
            <div className="flex items-center gap-1.5 mb-2">
              <FileText className="h-4 w-4 text-muted-foreground" />
              <span className="text-sm font-semibold">{t('itemInfo')}</span>
            </div>
            <InfoRow label={tCommon('type')}>
              <Badge variant="outline" className="text-xs">
                {t(`itemTypes.${assignment.item_type}`)}
              </Badge>
            </InfoRow>
            <InfoRow label={tCommon('id')} mono>{assignment.item_id}</InfoRow>
            <InfoRow label={t('assignmentMethod')}>
              {t(`methods.${assignment.assignment_method}`)}
            </InfoRow>
            <InfoRow label={t('priority')}>
              {t(`priorities.${priorityKey}`)} ({assignment.priority_level})
            </InfoRow>
            {assignment.notes && (
              <div className="pt-1 border-t mt-1">
                <span className="text-xs text-muted-foreground">{t('notes')}</span>
                <p className="text-xs mt-0.5">{assignment.notes}</p>
              </div>
            )}
          </CardContent>
        </Card>

        {/* Column 2: Agent Info */}
        <Card>
          <CardContent className="pt-4 pb-3 px-4 space-y-0.5">
            <div className="flex items-center gap-1.5 mb-2">
              <User className="h-4 w-4 text-muted-foreground" />
              <span className="text-sm font-semibold">{t('agentInfo')}</span>
            </div>
            <InfoRow label={t('agent')}>
              {assignment.agent_name || assignment.agent_profile_id}
            </InfoRow>
            {assignment.agent_name && (
              <InfoRow label={t('profileId')} mono>{assignment.agent_profile_id}</InfoRow>
            )}
            <InfoRow label={t('assignedBy')}>
              {assignment.assigned_by_name || (assignment.assigned_by_profile_id || null)}
            </InfoRow>
            {assignment.reassigned_to_profile_id && (
              <>
                <div className="border-t my-1" />
                <InfoRow label={t('reassignedTo')}>
                  {assignment.reassigned_to_name || assignment.reassigned_to_profile_id}
                </InfoRow>
                {assignment.reassignment_reason && (
                  <InfoRow label={t('reason')}>
                    <Badge variant="outline" className="text-xs">
                      {t(`reasons.${assignment.reassignment_reason}`)}
                    </Badge>
                  </InfoRow>
                )}
                {assignment.reassignment_notes && (
                  <InfoRow label={t('reassignmentNotes')}>{assignment.reassignment_notes}</InfoRow>
                )}
              </>
            )}
          </CardContent>
        </Card>

        {/* Column 3: Timeline */}
        <Card>
          <CardContent className="pt-4 pb-3 px-4 space-y-0.5">
            <div className="flex items-center gap-1.5 mb-2">
              <Calendar className="h-4 w-4 text-muted-foreground" />
              <span className="text-sm font-semibold">{t('timestamps')}</span>
            </div>
            <InfoRow label={t('assignedAt')}>
              <span title={fmtDate(assignment.assigned_at) || ''}>
                {fmtRelative(assignment.assigned_at)}
              </span>
            </InfoRow>
            {assignment.started_at && (
              <InfoRow label={t('startedAt')}>
                <span title={fmtDate(assignment.started_at) || ''}>
                  {fmtRelative(assignment.started_at)}
                </span>
              </InfoRow>
            )}
            {assignment.completed_at && (
              <InfoRow label={t('completedAt')}>
                <span title={fmtDate(assignment.completed_at) || ''}>
                  {fmtRelative(assignment.completed_at)}
                </span>
              </InfoRow>
            )}
            {assignment.reassigned_at && (
              <InfoRow label={t('reassignedAt')}>{fmtDate(assignment.reassigned_at)}</InfoRow>
            )}
            {assignment.deadline && (
              <InfoRow label={t('deadline')}>
                <span className="flex items-center gap-1">
                  {fmtDate(assignment.deadline)}
                  {assignment.deadline_met != null && (
                    <Badge variant={assignment.deadline_met ? 'default' : 'destructive'} className="text-[10px] px-1 py-0">
                      {assignment.deadline_met ? t('deadlineMet') : t('deadlineMissed')}
                    </Badge>
                  )}
                </span>
              </InfoRow>
            )}
            <div className="border-t my-1" />
            <InfoRow label={tCommon('createdAt')}>{fmtDate(assignment.created_at)}</InfoRow>
            <InfoRow label={tCommon('updatedAt')}>{fmtDate(assignment.updated_at)}</InfoRow>
          </CardContent>
        </Card>
      </div>

      {/* Performance — only shown when there's meaningful data */}
      {hasPerformance && (
        <Card>
          <CardContent className="py-3 px-4">
            <div className="flex items-center gap-1.5 mb-2">
              <Target className="h-4 w-4 text-muted-foreground" />
              <span className="text-sm font-semibold">{t('performance')}</span>
            </div>
            <div className="grid grid-cols-2 md:grid-cols-5 gap-4">
              {assignment.processing_duration_hours != null && (
                <div>
                  <span className="text-xs text-muted-foreground">{t('processingTime')}</span>
                  <p className="text-lg font-semibold">{assignment.processing_duration_hours.toFixed(1)}h</p>
                </div>
              )}
              {assignment.quality_score != null && (
                <div>
                  <span className="text-xs text-muted-foreground">{t('qualityScore')}</span>
                  <p className="text-lg font-semibold">{assignment.quality_score}/10</p>
                </div>
              )}
              {assignment.auto_assignment_score != null && (
                <div>
                  <span className="text-xs text-muted-foreground">{t('autoScore')}</span>
                  <p className="text-lg font-semibold">{assignment.auto_assignment_score}</p>
                </div>
              )}
              {assignment.validation_status && (
                <div>
                  <span className="text-xs text-muted-foreground">{t('validationStatus')}</span>
                  <div className="mt-1">
                    <Badge variant={assignment.validation_status === 'approved' ? 'default' : 'destructive'}>
                      {assignment.validation_status}
                    </Badge>
                  </div>
                </div>
              )}
              {assignment.rule_applied_id && (
                <div>
                  <span className="text-xs text-muted-foreground">{t('ruleApplied')}</span>
                  <p className="font-mono text-xs mt-1">{assignment.rule_applied_id}</p>
                </div>
              )}
            </div>
          </CardContent>
        </Card>
      )}

      {/* Cancel confirmation: the request returns to automatic dispatch */}
      <AlertDialog open={cancelDialogOpen} onOpenChange={setCancelDialogOpen}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t('bulkCancelTitle')}</AlertDialogTitle>
            <AlertDialogDescription>{t('bulkCancelDescription', { count: 1 })}</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{tCommon('cancel')}</AlertDialogCancel>
            <AlertDialogAction
              onClick={handleCancel}
              className="bg-destructive text-destructive-foreground hover:bg-destructive/90"
            >
              {t('confirmBulkCancel')}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  )
}
