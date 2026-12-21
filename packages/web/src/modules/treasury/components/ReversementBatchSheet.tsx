/**
 * Detail side panel of a reversement batch: amounts, accounts, lines
 * (paginated), history timeline, documents. Actions are offered ONLY from
 * `permissions` returned by the API (it re-checks each of them).
 */

'use client';

import { useState, type ReactNode } from 'react';
import { useLocale, useTranslations } from 'next-intl';
import {
  AlertTriangle,
  CheckCircle2,
  Download,
  FileText,
  Loader2,
  RefreshCw,
  Send,
  ShieldCheck,
  Undo2,
  Wallet,
  XCircle,
  type LucideIcon,
} from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Sheet, SheetContent, SheetDescription, SheetHeader, SheetTitle } from '@/components/ui/sheet';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs';
import {
  useReversementBatch,
  useReversementDocuments,
  useReversementLines,
  useSimpleBatchAction,
} from '../hooks/useReversements';
import type { ReversementAction, ReversementBatchDetail } from '../types/reversement';
import {
  LINES_PAGE_SIZE,
  blockedReason,
  formatDate,
  formatDateTime,
  formatMoney,
  isKnownEvent,
} from '../utils/reversement';
import { ReversementActionDialog, type DialogKind } from './ReversementActionDialogs';
import { MockAccountBadge, ReversementStatusBadge } from './ReversementBadges';
import { ReversementExecuteDialog } from './ReversementExecuteDialog';
import { CashLoadError } from './CashLoadError';

type ButtonAction = Exclude<ReversementAction, 'transfer_order'>;

/** Display order and look of each action the API may allow. */
const ACTIONS: ReadonlyArray<{ key: ButtonAction; icon: LucideIcon; variant: 'default' | 'outline' | 'destructive' }> = [
  { key: 'submit', icon: Send, variant: 'default' },
  { key: 'approve', icon: ShieldCheck, variant: 'default' },
  { key: 'execute', icon: Wallet, variant: 'default' },
  { key: 'confirm', icon: CheckCircle2, variant: 'default' },
  { key: 'refresh', icon: RefreshCw, variant: 'outline' },
  { key: 'return', icon: Undo2, variant: 'outline' },
  { key: 'cancel', icon: XCircle, variant: 'destructive' },
];

export function BatchActions({
  detail,
  canApprove,
  onAction,
  refreshing,
}: {
  detail: Pick<ReversementBatchDetail, 'status' | 'permissions'>;
  canApprove: boolean;
  onAction: (action: ButtonAction) => void;
  refreshing?: boolean;
}) {
  const t = useTranslations('treasury.reversements');
  const allowed = ACTIONS.filter((a) => detail.permissions.includes(a.key));
  const blocked = blockedReason(detail, canApprove);
  return (
    <div className="space-y-2">
      {blocked && (
        <p className="flex items-start gap-1.5 rounded-md bg-info-subtle p-2 text-xs text-info-subtle-foreground" role="note">
          <ShieldCheck className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden />
          {t(`detail.${blocked}`)}
        </p>
      )}
      {allowed.length === 0 ? (
        <p className="text-xs text-muted-foreground">{t('detail.noAction')}</p>
      ) : (
        <div className="flex flex-wrap gap-2">
          {allowed.map(({ key, icon: Icon, variant }) => (
            <Button
              key={key}
              size="sm"
              variant={variant}
              disabled={key === 'refresh' && refreshing}
              onClick={() => onAction(key)}
            >
              {key === 'refresh' && refreshing ? (
                <Loader2 className="mr-1 h-4 w-4 animate-spin" aria-hidden />
              ) : (
                <Icon className="mr-1 h-4 w-4" aria-hidden />
              )}
              {t(`actions.${key}`)}
            </Button>
          ))}
        </div>
      )}
    </div>
  );
}

export function Lines({ detail }: { detail: Pick<ReversementBatchDetail, 'id' | 'lines' | 'lines_total' | 'currency'> }) {
  const t = useTranslations('treasury.reversements');
  const locale = useLocale();
  const [page, setPage] = useState(1);
  const { items: rows, total, isLoading, error, refetch } = useReversementLines(detail, page);
  const pages = Math.max(1, Math.ceil(total / LINES_PAGE_SIZE));
  if (total === 0) return <p className="p-3 text-center text-xs text-muted-foreground">{t('detail.noLines')}</p>;
  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className="min-h-0 flex-1 overflow-auto rounded-md border">
        {isLoading ? (
          <div className="flex h-full items-center justify-center p-4">
            <Loader2 className="h-5 w-5 animate-spin text-muted-foreground" aria-label={t('common.loading')} />
          </div>
        ) : error ? (
          <CashLoadError error={error} onRetry={() => refetch()} />
        ) : (
        <table className="w-full text-xs">
          <thead className="sticky top-0 bg-muted text-left">
            <tr>
              <th className="px-2 py-1.5 font-medium">{t('lines.payment')}</th>
              <th className="px-2 py-1.5 font-medium">{t('lines.request')}</th>
              <th className="px-2 py-1.5 font-medium">{t('lines.heldAt')}</th>
              <th className="px-2 py-1.5 text-right font-medium">{t('lines.amount')}</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((l) => (
              <tr key={l.id} className="border-t">
                <td className="px-2 py-1">
                  <span className="font-medium">{l.payment_reference || '—'}</span>
                  {l.line_type === 'reversal' && (
                    <span className="ml-1 rounded bg-destructive-subtle px-1 text-[10px] text-destructive-subtle-foreground">
                      {t('lines.reversal')}
                    </span>
                  )}
                  <span className="block text-[11px] text-muted-foreground">
                    {[l.payment_method, l.receipt_number].filter(Boolean).join(' · ') || '—'}
                  </span>
                </td>
                <td className="px-2 py-1">
                  {l.request_reference || '—'}
                  {l.workflow_code && <span className="block text-[11px] text-muted-foreground">{l.workflow_code}</span>}
                </td>
                <td className="px-2 py-1">{formatDate(l.held_at, locale)}</td>
                <td className={`px-2 py-1 text-right tabular-nums ${l.amount < 0 ? 'text-destructive' : ''}`}>
                  {formatMoney(l.amount, locale, detail.currency)}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        )}
      </div>
      {pages > 1 && (
        <div className="flex items-center justify-between pt-1.5 text-[11px]">
          <Button size="sm" variant="ghost" disabled={page <= 1} onClick={() => setPage((p) => p - 1)}>
            {t('common.previous')}
          </Button>
          <span>{t('common.page', { page, pages })}</span>
          <Button size="sm" variant="ghost" disabled={page >= pages} onClick={() => setPage((p) => p + 1)}>
            {t('common.next')}
          </Button>
        </div>
      )}
    </div>
  );
}

function History({ detail }: { detail: ReversementBatchDetail }) {
  const t = useTranslations('treasury.reversements');
  const locale = useLocale();
  if (detail.events.length === 0) return <p className="p-3 text-center text-xs text-muted-foreground">{t('detail.noEvents')}</p>;
  return (
    <ol className="min-h-0 flex-1 space-y-2 overflow-auto border-l pl-3">
      {detail.events.map((e, i) => {
        const reason = typeof e.details?.reason === 'string' ? e.details.reason : null;
        const note = typeof e.details?.note === 'string' && e.details.note ? e.details.note : null;
        const ref = typeof e.details?.transfer_reference === 'string' ? e.details.transfer_reference : null;
        return (
          <li key={`${e.created_at}-${i}`} className="relative text-xs">
            <span className="absolute -left-[17px] top-1 h-2 w-2 rounded-full bg-primary" aria-hidden />
            <p className="font-medium">
              {isKnownEvent(e.action) ? t(`events.${e.action}`) : e.action}
              {e.to_status && e.from_status !== e.to_status && (
                <span className="ml-1 text-muted-foreground">→ {t(`status.${e.to_status}`)}</span>
              )}
            </p>
            <p className="text-[11px] text-muted-foreground">
              {formatDateTime(e.created_at, locale)} · {e.actor_name || t('events.system')}
            </p>
            {(reason || note || ref) && <p className="mt-0.5 rounded bg-muted p-1.5 text-[11px]">{reason || note || ref}</p>}
          </li>
        );
      })}
    </ol>
  );
}

function Body({ detail, canApprove }: { detail: ReversementBatchDetail; canApprove: boolean }) {
  const t = useTranslations('treasury.reversements');
  const locale = useLocale();
  const [dialog, setDialog] = useState<DialogKind | 'execute' | null>(null);
  const refresh = useSimpleBatchAction('refresh');
  const { openProof, download } = useReversementDocuments();
  const busyDoc = download.isPending ? download.variables?.doc : null;

  const info: Array<[string, ReactNode]> = [
    [t('detail.beneficiary'), `${detail.beneficiary_name} (${detail.beneficiary_entity_code})`],
    [t('detail.debtor'), `${detail.debtor_name} (${detail.debtor_entity_code})`],
    [t('detail.period'), `${formatDate(detail.period_start, locale)} – ${formatDate(detail.period_end, locale)}`],
    [t('detail.origin'), t(`origin.${detail.origin}`)],
    [
      t('detail.destination'),
      detail.destination_account_masked ? (
        <span className="inline-flex flex-wrap items-center gap-1">
          {`${detail.destination_bank ?? ''} · ${detail.destination_account_masked}`}
          <MockAccountBadge masked={detail.destination_account_masked} isMock={detail.destination_is_mock} />
        </span>
      ) : (
        <span className="text-destructive">{t('detail.noDestination')}</span>
      ),
    ],
    [t('detail.source'), detail.source_account_masked ? `${detail.source_bank ?? ''} · ${detail.source_account_masked}` : '—'],
    [t('detail.transferReference'), detail.transfer_reference || '—'],
    [t('detail.valueDate'), formatDate(detail.value_date, locale)],
    [t('detail.createdBy'), detail.created_by_name || '—'],
    [t('detail.approvedBy'), detail.approved_by_name || '—'],
    [t('detail.executedBy'), detail.executed_by_name || '—'],
    [t('detail.confirmedBy'), detail.confirmed_by_name || '—'],
  ];

  return (
    <div className="flex min-h-0 flex-1 flex-col gap-3">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <span className="text-xl font-semibold tabular-nums">{formatMoney(detail.total_amount, locale, detail.currency)}</span>
        <span className="text-xs text-muted-foreground">{t('detail.linesCount', { n: detail.lines_count })}</span>
      </div>
      {detail.stale_lines > 0 && (
        <p className="flex items-start gap-1.5 rounded-md bg-warning-subtle p-2 text-xs text-warning-subtle-foreground" role="alert">
          <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden />
          {t('detail.stale', { n: detail.stale_lines })}
        </p>
      )}
      {detail.overdue && (
        <p className="rounded-md bg-destructive-subtle p-2 text-xs text-destructive-subtle-foreground" role="alert">
          {t('detail.overdue')}
        </p>
      )}
      <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-xs">
        {info.map(([k, v]) => (
          <div key={k} className="contents">
            <dt className="text-muted-foreground">{k}</dt>
            <dd className="font-medium">{v}</dd>
          </div>
        ))}
      </dl>
      {detail.notes && <p className="rounded bg-muted p-2 text-[11px]">{detail.notes}</p>}

      <BatchActions
        detail={detail}
        canApprove={canApprove}
        refreshing={refresh.isPending}
        onAction={(a) => (a === 'refresh' ? refresh.mutate(detail.id) : setDialog(a))}
      />

      <div className="flex flex-wrap gap-1.5" aria-label={t('documents.title')}>
        {detail.permissions.includes('transfer_order') && (
          <Button size="sm" variant="ghost" disabled={busyDoc === 'transfer-order'} onClick={() => download.mutate({ id: detail.id, doc: 'transfer-order' })}>
            <FileText className="mr-1 h-4 w-4" aria-hidden /> {t('documents.transferOrder')}
          </Button>
        )}
        <Button size="sm" variant="ghost" disabled={busyDoc === 'statement-pdf'} onClick={() => download.mutate({ id: detail.id, doc: 'statement-pdf' })}>
          <Download className="mr-1 h-4 w-4" aria-hidden /> {t('documents.statementPdf')}
        </Button>
        <Button size="sm" variant="ghost" disabled={busyDoc === 'statement-xlsx'} onClick={() => download.mutate({ id: detail.id, doc: 'statement-xlsx' })}>
          <Download className="mr-1 h-4 w-4" aria-hidden /> {t('documents.statementXlsx')}
        </Button>
        {detail.has_proof && (
          <Button size="sm" variant="ghost" disabled={openProof.isPending} onClick={() => openProof.mutate(detail.id)}>
            <FileText className="mr-1 h-4 w-4" aria-hidden /> {t('documents.proof')}
          </Button>
        )}
      </div>

      <Tabs defaultValue="lines" className="flex min-h-0 flex-1 flex-col">
        <TabsList className="self-start">
          <TabsTrigger value="lines">{t('detail.tabLines', { n: detail.lines_total })}</TabsTrigger>
          <TabsTrigger value="history">{t('detail.tabHistory', { n: detail.events.length })}</TabsTrigger>
        </TabsList>
        <TabsContent value="lines" className="flex min-h-0 flex-1 flex-col">
          <Lines detail={detail} />
        </TabsContent>
        <TabsContent value="history" className="flex min-h-0 flex-1 flex-col">
          <History detail={detail} />
        </TabsContent>
      </Tabs>

      {dialog === 'execute' && <ReversementExecuteDialog batch={detail} onClose={() => setDialog(null)} />}
      {dialog && dialog !== 'execute' && (
        <ReversementActionDialog kind={dialog} batch={detail} onClose={() => setDialog(null)} />
      )}
    </div>
  );
}

export function ReversementBatchSheet({
  batchId,
  canApprove,
  onClose,
}: {
  batchId: string | null;
  canApprove: boolean;
  onClose: () => void;
}) {
  const t = useTranslations('treasury.reversements');
  const { data, isLoading, error, refetch } = useReversementBatch(batchId);
  return (
    <Sheet open={!!batchId} onOpenChange={(open) => !open && onClose()}>
      <SheetContent side="right" className="flex w-full flex-col gap-3 sm:max-w-2xl">
        <SheetHeader>
          <SheetTitle className="flex flex-wrap items-center gap-2 pr-6">
            {data?.reference ?? t('detail.title')}
            {data && <ReversementStatusBadge status={data.status} />}
          </SheetTitle>
          <SheetDescription>{t('detail.subtitle')}</SheetDescription>
        </SheetHeader>
        {isLoading ? (
          <div className="flex flex-1 items-center justify-center">
            <Loader2 className="h-5 w-5 animate-spin text-muted-foreground" aria-label={t('common.loading')} />
          </div>
        ) : error || !data ? (
          <CashLoadError error={error} onRetry={() => refetch()} />
        ) : (
          <Body key={data.id} detail={data} canApprove={canApprove} />
        )}
      </SheetContent>
    </Sheet>
  );
}
