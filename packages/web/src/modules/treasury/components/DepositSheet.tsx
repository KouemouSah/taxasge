/**
 * Detail side panel of a bank deposit (F4): amounts, destination account,
 * slip, sessions, history and the statement line that confirmed it.
 * Actions are offered ONLY from `permissions` returned by the API (it
 * re-checks each of them, four eyes included).
 */

'use client';

import { useState, type ReactNode } from 'react';
import { useLocale, useTranslations } from 'next-intl';
import { AlertTriangle, CheckCircle2, FileText, Loader2, Scale, Send, XCircle, type LucideIcon } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Sheet, SheetContent, SheetDescription, SheetHeader, SheetTitle } from '@/components/ui/sheet';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs';
import { useDeposit, useDepositDocuments } from '../hooks/useBank';
import type { DepositAction, DepositDetail } from '../types/bank';
import { depositGap, eventText, isKnownDepositEvent, slipPdfAvailable } from '../utils/bank';
import { formatDate, formatDateTime, formatMoney } from '../utils/reversement';
import { DepositActionDialog, type DepositDialogKind } from './DepositActionDialogs';
import { DepositStatusBadge } from './BankBadges';
import { MockAccountBadge } from './ReversementBadges';
import { CashLoadError } from './CashLoadError';

type ButtonAction = Exclude<DepositAction, 'slip_pdf'>;

/** Display order and look of each action the API may allow, and its dialog. */
const ACTIONS: ReadonlyArray<{
  key: ButtonAction;
  dialog: DepositDialogKind;
  icon: LucideIcon;
  variant: 'default' | 'outline' | 'destructive';
}> = [
  { key: 'send', dialog: 'send', icon: Send, variant: 'default' },
  { key: 'confirm_manual', dialog: 'confirm', icon: CheckCircle2, variant: 'default' },
  { key: 'resolve', dialog: 'resolve', icon: Scale, variant: 'default' },
  { key: 'cancel', dialog: 'cancel', icon: XCircle, variant: 'destructive' },
];

export function DepositActions({
  detail,
  onAction,
}: {
  detail: Pick<DepositDetail, 'permissions'>;
  onAction: (dialog: DepositDialogKind) => void;
}) {
  const t = useTranslations('treasury.deposits');
  const allowed = ACTIONS.filter((a) => detail.permissions.includes(a.key));
  if (allowed.length === 0) return <p className="text-xs text-muted-foreground">{t('detail.noAction')}</p>;
  return (
    <div className="flex flex-wrap gap-2">
      {allowed.map(({ key, dialog, icon: Icon, variant }) => (
        <Button key={key} size="sm" variant={variant} onClick={() => onAction(dialog)}>
          <Icon className="mr-1 h-4 w-4" aria-hidden />
          {t(`actions.${key}`)}
        </Button>
      ))}
    </div>
  );
}

function Sessions({ detail }: { detail: DepositDetail }) {
  const t = useTranslations('treasury.deposits');
  const tc = useTranslations('treasuryCash');
  const locale = useLocale();
  if (detail.sessions.length === 0) return <p className="p-3 text-center text-xs text-muted-foreground">{t('detail.noSessions')}</p>;
  return (
    <div className="min-h-0 flex-1 overflow-auto rounded-md border">
      <table className="w-full text-xs">
        <thead className="sticky top-0 bg-muted text-left">
          <tr>
            <th className="px-2 py-1.5 font-medium">{t('sessions.number')}</th>
            <th className="px-2 py-1.5 font-medium">{t('sessions.agent')}</th>
            <th className="px-2 py-1.5 font-medium">{t('sessions.date')}</th>
            <th className="px-2 py-1.5 text-right font-medium">{t('sessions.amount')}</th>
          </tr>
        </thead>
        <tbody>
          {detail.sessions.map((s) => (
            <tr key={s.id} className="border-t">
              <td className="px-2 py-1">
                <span className="font-medium">{s.session_number}</span>
                <span className="block text-[11px] text-muted-foreground">
                  {tc(`kind.${s.kind}`)}
                  {s.is_historical ? ` · ${t('sessions.historical')}` : ''}
                </span>
              </td>
              <td className="px-2 py-1">{s.agent_name || '—'}</td>
              <td className="px-2 py-1">{formatDate(s.business_date, locale)}</td>
              <td className="px-2 py-1 text-right tabular-nums">{formatMoney(s.amount, locale, detail.currency)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function History({ detail }: { detail: DepositDetail }) {
  const t = useTranslations('treasury.deposits');
  const locale = useLocale();
  if (detail.events.length === 0) return <p className="p-3 text-center text-xs text-muted-foreground">{t('detail.noEvents')}</p>;
  return (
    <ol className="min-h-0 flex-1 space-y-2 overflow-auto border-l pl-3">
      {detail.events.map((e, i) => {
        const text = eventText(e.details);
        return (
          <li key={`${e.created_at}-${i}`} className="relative text-xs">
            <span className="absolute -left-[17px] top-1 h-2 w-2 rounded-full bg-primary" aria-hidden />
            <p className="font-medium">
              {isKnownDepositEvent(e.action) ? t(`events.${e.action}`) : e.action}
              {e.to_status && e.from_status !== e.to_status && (
                <span className="ml-1 text-muted-foreground">→ {t(`status.${e.to_status}`)}</span>
              )}
            </p>
            <p className="text-[11px] text-muted-foreground">
              {formatDateTime(e.created_at, locale)} · {e.actor_name || t('events.system')}
            </p>
            {text && <p className="mt-0.5 rounded bg-muted p-1.5 text-[11px]">{text}</p>}
          </li>
        );
      })}
    </ol>
  );
}

function StatementLineInfo({ detail }: { detail: DepositDetail }) {
  const t = useTranslations('treasury.deposits');
  const locale = useLocale();
  const line = detail.statement_line;
  if (!line) {
    return (
      <p className="p-3 text-center text-xs text-muted-foreground">
        {detail.confirmation_mode === 'manual' ? t('detail.manualConfirmation') : t('detail.noStatementLine')}
      </p>
    );
  }
  return (
    <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 rounded-md border p-2 text-xs" data-testid="deposit-statement-line">
      <dt className="text-muted-foreground">{t('line.valueDate')}</dt>
      <dd>{formatDate(line.value_date, locale)}</dd>
      <dt className="text-muted-foreground">{t('line.amount')}</dt>
      <dd className="tabular-nums">{formatMoney(line.amount, locale, detail.currency)}</dd>
      <dt className="text-muted-foreground">{t('line.reference')}</dt>
      <dd>{line.bank_reference || '—'}</dd>
      <dt className="text-muted-foreground">{t('line.description')}</dt>
      <dd className="break-words">{line.description || '—'}</dd>
    </dl>
  );
}

function Body({ detail }: { detail: DepositDetail }) {
  const t = useTranslations('treasury.deposits');
  const locale = useLocale();
  const [dialog, setDialog] = useState<DepositDialogKind | null>(null);
  const { openSlip, slipPdf } = useDepositDocuments();
  const gap = depositGap(detail);
  const note = detail.cancel_reason || detail.resolution_note || detail.confirmation_note;

  const info: Array<[string, ReactNode]> = [
    [t('detail.entity'), `${detail.entity_name} (${detail.entity_code})`],
    [
      t('detail.account'),
      <span key="account" className="inline-flex flex-wrap items-center gap-1">
        {`${detail.bank_code ?? ''} · ${detail.account_label ?? ''} · ${detail.account_masked ?? '—'}`}
        <MockAccountBadge masked={detail.account_masked} isMock={detail.account_is_mock} />
      </span>,
    ],
    [t('detail.slip'), detail.slip_number ? `${detail.slip_number} · ${formatDate(detail.slip_date, locale)}` : '—'],
    [t('detail.confirmedAmount'), formatMoney(detail.confirmed_amount, locale, detail.currency)],
    [t('detail.mode'), detail.confirmation_mode ? t(`mode.${detail.confirmation_mode}`) : '—'],
    [t('detail.preparedBy'), `${detail.prepared_by_name || '—'} · ${formatDateTime(detail.prepared_at, locale)}`],
    [t('detail.carriedBy'), detail.carried_by_name || '—'],
    [t('detail.sentBy'), detail.sent_at ? `${detail.sent_by_name || '—'} · ${formatDateTime(detail.sent_at, locale)}` : '—'],
    [
      t('detail.confirmedBy'),
      detail.confirmed_at
        ? `${detail.confirmed_by_name || t('events.system')} · ${formatDateTime(detail.confirmed_at, locale)}`
        : '—',
    ],
  ];
  if (detail.resolved_at) info.push([t('detail.resolvedBy'), `${detail.resolved_by_name || '—'} · ${formatDateTime(detail.resolved_at, locale)}`]);
  if (detail.cancelled_at) info.push([t('detail.cancelledBy'), `${detail.cancelled_by_name || '—'} · ${formatDateTime(detail.cancelled_at, locale)}`]);

  return (
    <div className="flex min-h-0 flex-1 flex-col gap-3">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <span className="text-xl font-semibold tabular-nums">{formatMoney(detail.expected_amount, locale, detail.currency)}</span>
        <span className="text-xs text-muted-foreground">{t('detail.sessionsCount', { n: detail.sessions_count })}</span>
      </div>
      {detail.status === 'discrepancy' && gap != null && (
        <p className="flex items-start gap-1.5 rounded-md bg-destructive-subtle p-2 text-xs text-destructive-subtle-foreground" role="alert">
          <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden />
          {t('detail.gap', { amount: formatMoney(gap, locale, detail.currency) })}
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
      {note && <p className="rounded bg-muted p-2 text-[11px]">{note}</p>}

      <DepositActions detail={detail} onAction={setDialog} />

      {(detail.has_slip || slipPdfAvailable(detail)) && (
        <div className="flex flex-wrap gap-1.5" aria-label={t('documents.title')}>
          {detail.has_slip && (
            <Button size="sm" variant="ghost" disabled={openSlip.isPending} onClick={() => openSlip.mutate(detail.id)}>
              <FileText className="mr-1 h-4 w-4" aria-hidden /> {t('documents.slip')}
            </Button>
          )}
          {slipPdfAvailable(detail) && (
            <Button size="sm" variant="ghost" disabled={slipPdf.isPending} onClick={() => slipPdf.mutate(detail.id)}>
              {slipPdf.isPending ? (
                <Loader2 className="mr-1 h-4 w-4 animate-spin" aria-hidden />
              ) : (
                <FileText className="mr-1 h-4 w-4" aria-hidden />
              )}
              {t('documents.slipPdf')}
            </Button>
          )}
        </div>
      )}

      <Tabs defaultValue="sessions" className="flex min-h-0 flex-1 flex-col">
        <TabsList className="self-start">
          <TabsTrigger value="sessions">{t('detail.tabSessions', { n: detail.sessions.length })}</TabsTrigger>
          <TabsTrigger value="history">{t('detail.tabHistory', { n: detail.events.length })}</TabsTrigger>
          <TabsTrigger value="statement">{t('detail.tabStatement')}</TabsTrigger>
        </TabsList>
        <TabsContent value="sessions" className="flex min-h-0 flex-1 flex-col">
          <Sessions detail={detail} />
        </TabsContent>
        <TabsContent value="history" className="flex min-h-0 flex-1 flex-col">
          <History detail={detail} />
        </TabsContent>
        <TabsContent value="statement" className="flex min-h-0 flex-1 flex-col">
          <StatementLineInfo detail={detail} />
        </TabsContent>
      </Tabs>

      {dialog && <DepositActionDialog kind={dialog} deposit={detail} onClose={() => setDialog(null)} />}
    </div>
  );
}

export function DepositSheet({ depositId, onClose }: { depositId: string | null; onClose: () => void }) {
  const t = useTranslations('treasury.deposits');
  const tb = useTranslations('treasury.bank');
  const { data, isLoading, error, refetch } = useDeposit(depositId);
  return (
    <Sheet open={!!depositId} onOpenChange={(open) => !open && onClose()}>
      <SheetContent side="right" className="flex w-full flex-col gap-3 sm:max-w-2xl">
        <SheetHeader>
          <SheetTitle className="flex flex-wrap items-center gap-2 pr-6">
            {data?.reference ?? t('detail.title')}
            {data && <DepositStatusBadge status={data.status} />}
          </SheetTitle>
          <SheetDescription>{t('detail.subtitle')}</SheetDescription>
        </SheetHeader>
        {isLoading ? (
          <div className="flex flex-1 items-center justify-center">
            <Loader2 className="h-5 w-5 animate-spin text-muted-foreground" aria-label={tb('common.loading')} />
          </div>
        ) : error || !data ? (
          <CashLoadError error={error} onRetry={() => refetch()} />
        ) : (
          <Body key={data.id} detail={data} />
        )}
      </SheetContent>
    </Sheet>
  );
}
