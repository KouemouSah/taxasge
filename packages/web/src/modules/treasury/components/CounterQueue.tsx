/**
 * Counter queue (phase D) — treasury counter screen.
 *
 * Shared queue of the collecting entity, filtered by counter (site). The
 * citizen walks to any counter: the agent scans the payment slip QR (USB /
 * Bluetooth scanners type into the focused field and press Enter) or types
 * the reference, takes the payment with a renewable lease, then validates or
 * rejects it. "Next" takes the oldest free payment of the counter.
 *
 * Layout: no page scroll on desktop — the list and the detail panel scroll
 * inside their own column.
 */

'use client';

import { useCallback, useEffect, useMemo, useRef, useState, type KeyboardEvent, type ReactNode } from 'react';
import { useQuery } from '@tanstack/react-query';
import { useRouter } from 'next/navigation';
import { useLocale, useTranslations } from 'next-intl';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import {
  AlertCircle,
  Clock,
  CreditCard,
  Hourglass,
  Loader2,
  Lock,
  Package,
  RefreshCw,
  ScanLine,
  SkipForward,
  Unlock,
  X,
} from 'lucide-react';
import { treasuryApi } from '../services/api';
import { useCounterQueue, useLeaseTimer, useQueueActions } from '../hooks/useCounterQueue';
import { usePaymentActions } from '../hooks/usePaymentActions';
import { useTreasuryLocations } from '../hooks/useTreasuryLocations';
import type { QueueItem, QueueMethod, QueueSite } from '../types/queue';
import { formatCountdown, hoursSince, parseScanInput } from '../utils/queue';
import { PaymentDetailPanel } from './PaymentDetailPanel';
import { PaymentMethodBadge } from './PaymentStatusBadge';
import { SLABadge } from './SLABadge';
import { ReceiptSuccessDialog } from './ReceiptSuccessDialog';

/** Counter scopes understood by GET /treasury/queue (plus any site UUID). */
const SITE_SCOPES: ReadonlyArray<{ value: QueueSite; labelKey: 'siteMine' | 'siteAll' }> = [
  { value: 'mine', labelKey: 'siteMine' },
  { value: 'all', labelKey: 'siteAll' },
];

/** Payment methods handled at the counter (manual payments only). */
const METHOD_FILTERS: ReadonlyArray<{ value: QueueMethod | 'all'; labelKey: 'methodAll' | 'methodCash' | 'methodCheck' }> = [
  { value: 'all', labelKey: 'methodAll' },
  { value: 'cash', labelKey: 'methodCash' },
  { value: 'check', labelKey: 'methodCheck' },
];

interface ActiveClaim {
  paymentId: string;
  expiresAt: string | null;
}

function formatWaiting(hours: number | null): string {
  if (hours === null) return '';
  if (hours < 1) return `${Math.round(hours * 60)}m`;
  if (hours < 24) return `${Math.round(hours)}h`;
  return `${Math.round(hours / 24)}d`;
}

// =============================================================================
// LIST ROW
// =============================================================================

function QueueRow({
  item,
  active,
  busy,
  onOpen,
}: {
  item: QueueItem;
  active: boolean;
  busy: boolean;
  onOpen: (item: QueueItem) => void;
}) {
  const t = useTranslations('treasuryQueue');
  const locale = useLocale();
  const waiting = hoursSince(item.createdAt);
  const longWait = (waiting ?? 0) > 8;
  const disabled = item.claimedByOther || busy;
  const amount = new Intl.NumberFormat(locale, { maximumFractionDigits: 0 }).format(item.amount);

  return (
    <li>
      <button
        type="button"
        onClick={() => onOpen(item)}
        disabled={disabled}
        aria-current={active ? 'true' : undefined}
        aria-label={t('openPayment', { reference: item.paymentReference })}
        className={`w-full min-h-[44px] text-left p-3 border-b transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:cursor-not-allowed disabled:opacity-60 ${
          active ? 'bg-accent border-l-4 border-l-primary' : 'hover:bg-accent/50'
        }`}
      >
        <div className="flex items-center justify-between gap-2">
          <span className="font-mono text-sm font-medium truncate">{item.paymentReference}</span>
          <span className="text-sm font-bold whitespace-nowrap">
            {amount} {item.currency}
          </span>
        </div>
        <div className="flex items-center justify-between gap-2 mt-1 text-xs text-muted-foreground">
          <span className="truncate">{item.payerName || item.serviceReference || '—'}</span>
          {item.treasuryLocationName && <span className="truncate">{item.treasuryLocationName}</span>}
        </div>
        <div className="flex items-center gap-1.5 mt-1.5 flex-wrap">
          <PaymentMethodBadge method={item.paymentMethod} />
          <SLABadge slaTargetDate={item.slaTargetDate} workflowStatus={item.workflowStatus} />
          {item.batchReference && (
            <Badge variant="outline" className="h-5 px-1.5 text-[11px]">
              <Package className="h-3 w-3 mr-1" aria-hidden="true" />
              {item.batchReference}
            </Badge>
          )}
          {item.claimedByMe && (
            <Badge className="h-5 px-1.5 text-[11px] bg-success-subtle text-success-subtle-foreground hover:bg-success-subtle">
              <Unlock className="h-3 w-3 mr-1" aria-hidden="true" />
              {t('badgeMine')}
            </Badge>
          )}
          {item.claimedByOther && (
            <Badge variant="secondary" className="h-5 px-1.5 text-[11px]">
              <Lock className="h-3 w-3 mr-1" aria-hidden="true" />
              {t('badgeTaken')}
            </Badge>
          )}
          {waiting !== null && waiting > 0 && (
            <span
              className={`text-[11px] flex items-center gap-0.5 ${longWait ? 'text-destructive' : 'text-muted-foreground'}`}
            >
              <Clock className="h-3 w-3" aria-hidden="true" />
              {formatWaiting(waiting)}
            </span>
          )}
        </div>
      </button>
    </li>
  );
}

// =============================================================================
// LEASE BAR
// =============================================================================

function LeaseBar({
  remainingMs,
  renewing,
  onRenew,
  onRelease,
  onReclaim,
}: {
  remainingMs: number;
  renewing: boolean;
  onRenew: () => void;
  onRelease: () => void;
  onReclaim: () => void;
}) {
  const t = useTranslations('treasuryQueue');
  const expired = remainingMs <= 0;
  return (
    <div
      role="status"
      aria-live="polite"
      className={`flex items-center justify-between gap-2 px-3 py-2 border-b text-sm shrink-0 ${
        expired ? 'bg-warning-subtle text-warning-subtle-foreground' : 'bg-success-subtle text-success-subtle-foreground'
      }`}
    >
      <span className="flex items-center gap-2">
        <Hourglass className="h-4 w-4" aria-hidden="true" />
        {expired ? t('leaseExpired') : t('leaseHeld', { time: formatCountdown(remainingMs) })}
      </span>
      <span className="flex items-center gap-1">
        {expired ? (
          <Button size="sm" variant="outline" className="min-h-[36px]" onClick={onReclaim}>
            <RefreshCw className="h-4 w-4 mr-1" aria-hidden="true" />
            {t('reclaim')}
          </Button>
        ) : (
          <>
            <Button size="sm" variant="ghost" className="min-h-[36px]" onClick={onRenew} disabled={renewing}>
              {renewing ? <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" /> : <RefreshCw className="h-4 w-4 mr-1" aria-hidden="true" />}
              {t('renew')}
            </Button>
            <Button size="sm" variant="ghost" className="min-h-[36px]" onClick={onRelease}>
              <X className="h-4 w-4 mr-1" aria-hidden="true" />
              {t('release')}
            </Button>
          </>
        )}
      </span>
    </div>
  );
}

// =============================================================================
// MAIN VIEW
// =============================================================================

/** Below md the detail column is hidden: open the full-page detail instead (it claims itself). */
function isDesktop(): boolean {
  return typeof window !== 'undefined' && window.matchMedia('(min-width: 768px)').matches;
}

export function CounterQueue({ headerActions }: { headerActions?: ReactNode }) {
  const t = useTranslations('treasuryQueue');
  const locale = useLocale();
  const router = useRouter();
  const openFullPage = useCallback(
    (paymentId: string) => router.push(`/${locale}/dashboard/agent/treasury/validation/${paymentId}`),
    [router, locale],
  );
  const scanRef = useRef<HTMLInputElement>(null);

  const [site, setSite] = useState<QueueSite>('mine');
  const [method, setMethod] = useState<QueueMethod | 'all'>('all');
  const [scanValue, setScanValue] = useState('');
  const [lookupResults, setLookupResults] = useState<QueueItem[] | null>(null);
  const [active, setActive] = useState<ActiveClaim | null>(null);
  const [receipt, setReceipt] = useState<{ receiptNumber: string; paymentId: string } | null>(null);

  const methodParam = method === 'all' ? undefined : method;
  const queue = useCounterQueue({ site, method: methodParam });
  const { data: locations } = useTreasuryLocations();
  const { lookup, claim, next, renew, release } = useQueueActions();
  const { validatePayment, rejectPayment, escalatePayment, isValidating, isRejecting, isEscalating } =
    usePaymentActions();

  const items = useMemo(() => queue.data?.pages.flatMap((p) => p.items) ?? [], [queue.data]);
  const counts = queue.data?.pages[0]?.counts;
  const shown = lookupResults ?? items;

  // ---- active payment detail (loaded once the claim is held) ----
  const detail = useQuery({
    queryKey: ['treasury-counter-detail', active?.paymentId],
    queryFn: () => treasuryApi.getPaymentDetails(active!.paymentId),
    enabled: !!active,
    staleTime: 10 * 1000,
  });

  // ---- release the previous claim when the agent moves on or leaves ----
  // Payments validated/rejected here are not released (the backend already
  // freed them); everything else returns to the shared queue.
  const settled = useRef<Set<string>>(new Set());
  const releaseMutate = release.mutate;
  useEffect(() => {
    const held = active?.paymentId;
    const settledIds = settled.current;
    return () => {
      if (held && !settledIds.has(held)) releaseMutate(held);
    };
  }, [active?.paymentId, releaseMutate]);

  const focusScan = () => window.setTimeout(() => scanRef.current?.focus(), 0);

  const takePayment = useCallback(
    async (item: QueueItem) => {
      if (item.claimedByOther) return;
      if (!isDesktop()) {
        openFullPage(item.paymentId);
        return;
      }
      if (item.claimedByMe && item.claimExpiresAt) {
        setActive({ paymentId: item.paymentId, expiresAt: item.claimExpiresAt });
        return;
      }
      try {
        const result = await claim.mutateAsync(item.paymentId);
        settled.current.delete(item.paymentId);
        setActive({ paymentId: item.paymentId, expiresAt: result.claimExpiresAt });
      } catch {
        // toast already shown by useQueueActions
      }
    },
    [claim, openFullPage],
  );

  const onScanSubmit = async () => {
    const scan = parseScanInput(scanValue);
    if (scan.kind === 'empty') return;
    try {
      const found = await lookup.mutateAsync(scan.query);
      setScanValue('');
      if (found.length === 1) {
        setLookupResults(null);
        await takePayment(found[0]);
      } else {
        setLookupResults(found);
      }
    } catch {
      // toast already shown
    } finally {
      focusScan();
    }
  };

  const onNext = async () => {
    try {
      const item = await next.mutateAsync({ site, method: methodParam });
      if (!item) return;
      if (!isDesktop()) {
        openFullPage(item.paymentId);
        return;
      }
      settled.current.delete(item.paymentId);
      setActive({ paymentId: item.paymentId, expiresAt: item.claimExpiresAt });
    } catch {
      // toast already shown
    }
  };

  const doRenew = useCallback(async () => {
    if (!active) return;
    try {
      const result = await renew.mutateAsync(active.paymentId);
      setActive((cur) => (cur && cur.paymentId === result.paymentId ? { ...cur, expiresAt: result.claimExpiresAt } : cur));
    } catch {
      // toast already shown; countdown reaches 0 and offers "reclaim"
    }
  }, [active, renew]);

  const remaining = useLeaseTimer({ expiresAt: active?.expiresAt, onRenew: doRenew, enabled: !!active });

  const onRelease = () => {
    setActive(null);
    focusScan();
  };

  const onReclaim = async () => {
    if (!active) return;
    try {
      const result = await claim.mutateAsync(active.paymentId);
      setActive({ paymentId: active.paymentId, expiresAt: result.claimExpiresAt });
    } catch {
      setActive(null);
    }
  };

  const finish = (paymentId: string) => {
    settled.current.add(paymentId);
    setActive(null);
    setLookupResults(null);
    focusScan();
  };

  const onValidate = async (paymentId: string, comment?: string) => {
    const result = await validatePayment.mutateAsync({ paymentId, request: comment ? { comment } : undefined });
    if (result.success === false) return;
    finish(paymentId);
    if (result.receiptNumber) setReceipt({ receiptNumber: result.receiptNumber, paymentId });
  };

  const onReject = async (paymentId: string, reason: string) => {
    const result = await rejectPayment.mutateAsync({ paymentId, request: { reason } });
    if (result.success === false) return;
    finish(paymentId);
  };

  const onEscalate = async (paymentId: string, reason: string, level: string) => {
    await escalatePayment.mutateAsync({ paymentId, reason, level });
    finish(paymentId);
  };

  const busy = claim.isPending || next.isPending;

  return (
    <div className="dashboard-full-bleed flex flex-col h-[calc(100vh-4rem)]">
      {/* ---- Top bar ---- */}
      <div className="flex flex-col gap-3 px-4 md:px-6 pt-4 pb-3 border-b shrink-0">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h1 className="text-2xl font-bold tracking-tight">{t('title')}</h1>
            <p className="text-sm text-muted-foreground">{t('subtitle')}</p>
          </div>
          {headerActions}
        </div>
        <div className="flex flex-col lg:flex-row lg:items-end gap-2">
          <div className="flex-1 flex gap-2" role="search">
            <div className="flex-1">
              <Label htmlFor="counter-scan" className="sr-only">
                {t('scanLabel')}
              </Label>
              <div className="relative">
                <ScanLine className="absolute left-3 top-1/2 -translate-y-1/2 h-5 w-5 text-muted-foreground" aria-hidden="true" />
                <Input
                  id="counter-scan"
                  ref={scanRef}
                  autoFocus
                  autoComplete="off"
                  spellCheck={false}
                  value={scanValue}
                  onChange={(e) => setScanValue(e.target.value)}
                  onKeyDown={(e: KeyboardEvent<HTMLInputElement>) => {
                    // Scanners in keyboard-wedge mode end the payload with Enter.
                    if (e.key === 'Enter') {
                      e.preventDefault();
                      void onScanSubmit();
                    }
                  }}
                  placeholder={t('scanPlaceholder')}
                  className="pl-10 h-11 font-mono"
                />
              </div>
            </div>
            <Button
              type="button"
              className="h-11"
              onClick={() => void onScanSubmit()}
              disabled={lookup.isPending || !scanValue.trim()}
            >
              {lookup.isPending ? <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" /> : t('search')}
            </Button>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <Select value={site} onValueChange={(v) => { setSite(v); setLookupResults(null); }}>
              <SelectTrigger className="h-11 w-[180px]" aria-label={t('siteLabel')}>
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {SITE_SCOPES.map((scope) => (
                  <SelectItem key={scope.value} value={scope.value}>
                    {t(scope.labelKey)}
                  </SelectItem>
                ))}
                {(locations ?? []).map((loc) => (
                  <SelectItem key={loc.id} value={loc.id}>
                    {loc.location_name}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
            <Select value={method} onValueChange={(v) => setMethod(v as QueueMethod | 'all')}>
              <SelectTrigger className="h-11 w-[150px]" aria-label={t('methodLabel')}>
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {METHOD_FILTERS.map((option) => (
                  <SelectItem key={option.value} value={option.value}>
                    {t(option.labelKey)}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
            <Button className="h-11" onClick={onNext} disabled={busy}>
              {next.isPending ? (
                <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
              ) : (
                <SkipForward className="h-4 w-4 mr-1" aria-hidden="true" />
              )}
              {t('next')}
            </Button>
          </div>
        </div>
        {counts && (
          <div className="flex flex-wrap gap-2 text-xs" aria-live="polite">
            <Badge variant="secondary">{t('countSite', { count: counts.site })}</Badge>
            <Badge variant="secondary">{t('countEntity', { count: counts.entity })}</Badge>
            <Badge variant="secondary">{t('countMine', { count: counts.mine })}</Badge>
          </div>
        )}
      </div>

      {/* ---- Body: list | detail ---- */}
      <div className="flex-1 min-h-0 grid grid-cols-1 md:grid-cols-[minmax(300px,2fr)_3fr]">
        <section aria-label={t('listLabel')} className="flex flex-col min-h-0 border-r">
          {lookupResults && (
            <div className="flex items-center justify-between px-3 py-2 border-b bg-info-subtle text-info-subtle-foreground text-sm shrink-0">
              <span>{t('lookupResults', { count: lookupResults.length })}</span>
              <Button size="sm" variant="ghost" className="min-h-[36px]" onClick={() => setLookupResults(null)}>
                <X className="h-4 w-4 mr-1" aria-hidden="true" />
                {t('clearLookup')}
              </Button>
            </div>
          )}
          <div className="flex-1 overflow-y-auto">
            {queue.isLoading && !lookupResults ? (
              <div className="flex items-center justify-center py-10" aria-busy="true">
                <Loader2 className="h-6 w-6 animate-spin text-muted-foreground" aria-hidden="true" />
                <span className="sr-only">{t('loading')}</span>
              </div>
            ) : queue.isError && !lookupResults ? (
              <div className="flex flex-col items-center justify-center gap-2 py-10 text-sm text-muted-foreground">
                <AlertCircle className="h-6 w-6 text-destructive" aria-hidden="true" />
                <p>{t('loadError')}</p>
                <Button size="sm" variant="outline" onClick={() => queue.refetch()}>
                  {t('retry')}
                </Button>
              </div>
            ) : shown.length === 0 ? (
              <div className="flex flex-col items-center justify-center gap-2 py-10 text-sm text-muted-foreground">
                <CreditCard className="h-8 w-8 opacity-40" aria-hidden="true" />
                <p>{t('empty')}</p>
              </div>
            ) : (
              <ul>
                {shown.map((item) => (
                  <QueueRow
                    key={item.paymentId}
                    item={item}
                    active={active?.paymentId === item.paymentId}
                    busy={busy}
                    onOpen={takePayment}
                  />
                ))}
              </ul>
            )}
            {!lookupResults && queue.hasNextPage && (
              <div className="p-3">
                <Button
                  variant="outline"
                  className="w-full min-h-[44px]"
                  onClick={() => queue.fetchNextPage()}
                  disabled={queue.isFetchingNextPage}
                >
                  {queue.isFetchingNextPage && <Loader2 className="h-4 w-4 mr-1 animate-spin" aria-hidden="true" />}
                  {t('loadMore')}
                </Button>
              </div>
            )}
          </div>
        </section>

        <section aria-label={t('detailLabel')} className="hidden md:flex flex-col min-h-0">
          {active ? (
            <>
              <LeaseBar
                remainingMs={remaining}
                renewing={renew.isPending}
                onRenew={doRenew}
                onRelease={onRelease}
                onReclaim={onReclaim}
              />
              {detail.isLoading ? (
                <div className="flex flex-1 items-center justify-center" aria-busy="true">
                  <Loader2 className="h-6 w-6 animate-spin text-muted-foreground" aria-hidden="true" />
                  <span className="sr-only">{t('loading')}</span>
                </div>
              ) : detail.isError || !detail.data ? (
                <div className="flex flex-1 flex-col items-center justify-center gap-2 text-sm text-muted-foreground">
                  <AlertCircle className="h-6 w-6 text-destructive" aria-hidden="true" />
                  <p>{t('detailError')}</p>
                  <Button size="sm" variant="outline" onClick={() => detail.refetch()}>
                    {t('retry')}
                  </Button>
                </div>
              ) : (
                <div className="flex-1 min-h-0 flex flex-col">
                  <PaymentDetailPanel
                    payment={detail.data}
                    onValidate={onValidate}
                    onReject={onReject}
                    onEscalate={onEscalate}
                    isValidating={isValidating}
                    isRejecting={isRejecting}
                    isEscalating={isEscalating}
                    actionsLocked={remaining <= 0}
                  />
                </div>
              )}
            </>
          ) : (
            <div className="flex flex-1 flex-col items-center justify-center gap-2 text-sm text-muted-foreground p-6 text-center">
              <ScanLine className="h-12 w-12 opacity-30" aria-hidden="true" />
              <p>{t('idleHint')}</p>
            </div>
          )}
        </section>
      </div>

      {receipt && (
        <ReceiptSuccessDialog
          open={!!receipt}
          onClose={() => {
            setReceipt(null);
            focusScan();
          }}
          receiptNumber={receipt.receiptNumber}
          paymentId={receipt.paymentId}
        />
      )}
    </div>
  );
}

export default CounterQueue;
