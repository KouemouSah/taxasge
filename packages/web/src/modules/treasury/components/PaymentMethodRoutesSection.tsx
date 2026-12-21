/**
 * Method → provider routing (phase F6b): which providers serve each
 * electronic method, by priority, with their flow and readiness. Only a
 * method with at least one READY route is offered to citizens.
 * Editing (active flag, priority) needs treasury.manage_settings; the API
 * enforces it, the controls are hidden without it.
 */

'use client';

import { useState, type KeyboardEvent } from 'react';
import { useTranslations } from 'next-intl';
import { AlertTriangle, Loader2, RefreshCw, Route } from 'lucide-react';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Switch } from '@/components/ui/switch';
import {
  useCanManageTreasurySettings,
  useCollectionErrorMessage,
  useMethodRoutes,
  useSetMethodRoute,
} from '../hooks/useCollection';
import type { PaymentMethodRoute } from '../types/collection';
import { groupRoutesByMethod, parseRoutePriority, ROUTE_PRIORITY_MAX, ROUTE_PRIORITY_MIN } from '../utils/collection';

function PriorityCell({
  route,
  label,
  disabled,
  onSave,
}: {
  route: PaymentMethodRoute;
  label: string;
  disabled: boolean;
  onSave: (priority: number) => void;
}) {
  const [draft, setDraft] = useState<string | null>(null);
  const value = draft ?? String(route.priority);
  const parsed = parseRoutePriority(value);
  const commit = () => {
    if (draft === null) return;
    if (parsed !== null && parsed !== route.priority) onSave(parsed);
    setDraft(null);
  };
  return (
    <Input
      type="number"
      inputMode="numeric"
      min={ROUTE_PRIORITY_MIN}
      max={ROUTE_PRIORITY_MAX}
      value={value}
      onChange={(e) => setDraft(e.target.value)}
      onBlur={commit}
      onKeyDown={(e: KeyboardEvent<HTMLInputElement>) => {
        if (e.key === 'Enter') commit();
        if (e.key === 'Escape') setDraft(null);
      }}
      disabled={disabled}
      aria-label={label}
      aria-invalid={parsed === null}
      className="h-9 w-20"
    />
  );
}

export function PaymentMethodRoutesSection() {
  const t = useTranslations('treasuryCollection');
  const { data, isLoading, isFetching, error, refetch } = useMethodRoutes();
  const setRoute = useSetMethodRoute();
  const canManage = useCanManageTreasurySettings();
  const errorMessage = useCollectionErrorMessage();

  const save = (r: PaymentMethodRoute, change: Partial<Pick<PaymentMethodRoute, 'priority' | 'is_active'>>) =>
    setRoute.mutate({
      payment_method: r.payment_method,
      provider_code: r.provider_code,
      priority: change.priority ?? r.priority,
      is_active: change.is_active ?? r.is_active,
    });

  return (
    <section className="flex max-h-[45%] min-h-0 shrink-0 flex-col border-b" aria-labelledby="method-routes-title">
      <header className="flex items-center justify-between gap-2 px-3 py-2">
        <div className="min-w-0">
          <h3 id="method-routes-title" className="flex items-center gap-1.5 text-sm font-semibold">
            <Route className="h-4 w-4" aria-hidden /> {t('methodRoutes.title')}
          </h3>
          <p className="text-[11px] text-muted-foreground">
            {t('methodRoutes.hint')}
            {!canManage && <> · {t('methodRoutes.readOnly')}</>}
          </p>
        </div>
        <Button
          size="icon"
          variant="ghost"
          className="h-11 w-11 shrink-0"
          onClick={() => refetch()}
          disabled={isFetching}
          aria-label={t('common.refresh')}
        >
          <RefreshCw className={`h-4 w-4 ${isFetching ? 'animate-spin' : ''}`} aria-hidden />
        </Button>
      </header>

      <div className="min-h-0 flex-1 overflow-auto">
        {isLoading ? (
          <div className="flex items-center justify-center py-4">
            <Loader2 className="h-4 w-4 animate-spin text-muted-foreground" aria-label={t('common.loading')} />
          </div>
        ) : error || !data ? (
          <p className="px-3 py-2 text-xs text-destructive" role="alert">
            {error ? errorMessage(error) : t('errors.title')}
          </p>
        ) : data.length === 0 ? (
          <p className="px-3 py-2 text-xs text-muted-foreground">{t('methodRoutes.empty')}</p>
        ) : (
          <table className="w-full text-xs">
            <thead className="sticky top-0 bg-background">
              <tr className="border-b text-left text-muted-foreground">
                <th className="px-3 py-1.5 font-medium">{t('methodRoutes.method')}</th>
                <th className="px-3 py-1.5 font-medium">{t('methodRoutes.provider')}</th>
                <th className="px-3 py-1.5 font-medium">{t('methodRoutes.flow')}</th>
                <th className="px-3 py-1.5 font-medium">{t('methodRoutes.state')}</th>
                <th className="px-3 py-1.5 font-medium">{t('methodRoutes.priority')}</th>
                <th className="px-3 py-1.5 font-medium">{t('methodRoutes.active')}</th>
              </tr>
            </thead>
            <tbody>
              {groupRoutesByMethod(data).map((group) => {
                const methodLabel = t(`methodRoutes.methods.${group.method}`);
                const span = Math.max(group.routes.length, 1);
                return group.routes.length === 0 ? (
                  <tr key={group.method} className="border-b align-middle last:border-0">
                    <th scope="row" className="px-3 py-2 text-left font-medium">{methodLabel}</th>
                    <td colSpan={5} className="px-3 py-2">
                      <span className="inline-flex items-center gap-1 text-warning-subtle-foreground">
                        <AlertTriangle className="h-3 w-3" aria-hidden /> {t('methodRoutes.notOffered')}
                      </span>
                    </td>
                  </tr>
                ) : (
                  group.routes.map((r, i) => {
                    const labels = { provider: r.provider_name, method: methodLabel };
                    return (
                      <tr key={`${r.payment_method}-${r.provider_code}`} className="border-b align-middle last:border-0">
                        {i === 0 && (
                          <th scope="row" rowSpan={span} className="px-3 py-2 text-left align-top font-medium">
                            {methodLabel}
                            {!group.offered && (
                              <span className="mt-1 flex items-center gap-1 text-[11px] font-normal text-warning-subtle-foreground">
                                <AlertTriangle className="h-3 w-3 shrink-0" aria-hidden /> {t('methodRoutes.notOffered')}
                              </span>
                            )}
                          </th>
                        )}
                        <td className="px-3 py-2">
                          <div className="font-medium">{r.provider_name}</div>
                          <div className="font-mono text-[11px] text-muted-foreground">{r.provider_code}</div>
                        </td>
                        <td className="px-3 py-2">
                          <Badge variant="outline">{t(`methodRoutes.flows.${r.flow ?? 'unknown'}`)}</Badge>
                        </td>
                        <td className="px-3 py-2">
                          <span
                            className={`inline-flex rounded px-1.5 py-0.5 text-[11px] ${
                              r.ready
                                ? 'bg-success-subtle text-success-subtle-foreground'
                                : 'bg-muted text-muted-foreground'
                            }`}
                          >
                            {r.ready ? t('methodRoutes.ready') : t('methodRoutes.notReady')}
                          </span>
                        </td>
                        <td className="px-3 py-2">
                          {canManage ? (
                            <PriorityCell
                              key={r.priority}
                              route={r}
                              label={t('methodRoutes.priorityLabel', labels)}
                              disabled={setRoute.isPending}
                              onSave={(priority) => save(r, { priority })}
                            />
                          ) : (
                            <span className="tabular-nums">{r.priority}</span>
                          )}
                        </td>
                        <td className="px-3 py-2">
                          {canManage ? (
                            <Switch
                              checked={r.is_active}
                              onCheckedChange={(is_active) => save(r, { is_active })}
                              disabled={setRoute.isPending}
                              aria-label={t('methodRoutes.activeLabel', labels)}
                            />
                          ) : (
                            <span>{r.is_active ? '✓' : '—'}</span>
                          )}
                        </td>
                      </tr>
                    );
                  })
                );
              })}
            </tbody>
          </table>
        )}
      </div>
    </section>
  );
}
