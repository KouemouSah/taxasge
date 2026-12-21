/**
 * Reversement policy per entity (F3, treasury.manage_settings): own policy
 * (or inherit from the parent), effective policy, and a warning when an
 * entity paid by transfer has no reversement account.
 */

'use client';

import { useLocale, useTranslations } from 'next-intl';
import { AlertTriangle, Loader2 } from 'lucide-react';
import { Badge } from '@/components/ui/badge';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import { cn } from '@/core/utils';
import { useReversementPolicies, useSetReversementPolicy } from '../hooks/useReversements';
import type { ReversementPolicyRow } from '../types/reversement';
import {
  POLICY_CHOICES,
  choiceAllowed,
  formatDateTime,
  isInherited,
  missingAccount,
  policyChoice,
  type PolicyChoice,
} from '../utils/reversement';
import { CashLoadError } from './CashLoadError';

function PolicyRow({ row, canEdit }: { row: ReversementPolicyRow; canEdit: boolean }) {
  const t = useTranslations('treasury.reversements');
  const locale = useLocale();
  const setPolicy = useSetReversementPolicy();
  const busy = setPolicy.isPending;
  const onChange = (choice: string) => {
    const c = choice as PolicyChoice;
    if (c === policyChoice(row)) return;
    setPolicy.mutate({ entityCode: row.entity_code, input: { policy: c === 'inherit' ? null : c, notes: row.notes } });
  };
  return (
    <tr className="border-t align-top">
      <td className="px-3 py-2">
        <p className="font-medium">{row.name}</p>
        <p className="text-[11px] text-muted-foreground">
          {row.entity_code} · {row.entity_type}
          {row.parent_code && ` · ${t('policies.parent', { parent: row.parent_code })}`}
        </p>
      </td>
      <td className="px-3 py-2">
        <div className="flex items-center gap-1.5">
          <Select value={policyChoice(row)} onValueChange={onChange} disabled={!canEdit || busy}>
            <SelectTrigger className="h-9 w-44 text-xs" aria-label={t('policies.own', { entity: row.name })}>
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {POLICY_CHOICES.map((c) => (
                <SelectItem key={c} value={c} disabled={!choiceAllowed(row.entity_code, c)}>
                  {t(`policies.choice.${c}`)}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
          {busy && <Loader2 className="h-4 w-4 animate-spin text-muted-foreground" aria-hidden />}
        </div>
      </td>
      <td className="px-3 py-2">
        <Badge
          variant="outline"
          className={cn(
            'border-transparent text-[11px]',
            row.effective_policy === 'transfer'
              ? 'bg-info-subtle text-info-subtle-foreground'
              : 'bg-muted text-muted-foreground',
          )}
        >
          {t(`policies.choice.${row.effective_policy}`)}
        </Badge>
        {isInherited(row) && (
          <p className="mt-0.5 text-[11px] text-muted-foreground">
            {row.parent_code ? t('policies.inheritedFrom', { parent: row.parent_code }) : t('policies.default')}
          </p>
        )}
        {missingAccount(row) && (
          <p className="mt-0.5 flex items-center gap-1 text-[11px] text-destructive" role="alert">
            <AlertTriangle className="h-3 w-3" aria-hidden /> {t('policies.noAccount')}
          </p>
        )}
      </td>
      <td className="px-3 py-2 text-[11px] text-muted-foreground">
        {row.updated_at ? (
          <>
            {formatDateTime(row.updated_at, locale)}
            {row.updated_by_name && <span className="block">{row.updated_by_name}</span>}
          </>
        ) : (
          '—'
        )}
        {row.notes && <span className="block italic">{row.notes}</span>}
      </td>
    </tr>
  );
}

export function ReversementPoliciesPanel({ canEdit }: { canEdit: boolean }) {
  const t = useTranslations('treasury.reversements');
  const { data, isLoading, error, refetch } = useReversementPolicies();
  const rows = data ?? [];
  const missing = rows.filter(missingAccount).length;
  if (isLoading) {
    return (
      <div className="flex h-full items-center justify-center">
        <Loader2 className="h-5 w-5 animate-spin text-muted-foreground" aria-label={t('common.loading')} />
      </div>
    );
  }
  if (error) return <CashLoadError error={error} onRetry={() => refetch()} />;
  return (
    <section className="flex h-full min-h-0 flex-col gap-2">
      <p className="shrink-0 text-xs text-muted-foreground">{t('policies.help')}</p>
      {missing > 0 && (
        <p className="flex shrink-0 items-center gap-1.5 rounded-md bg-warning-subtle p-2 text-xs text-warning-subtle-foreground" role="alert">
          <AlertTriangle className="h-3.5 w-3.5" aria-hidden /> {t('policies.missingBanner', { n: missing })}
        </p>
      )}
      <div className="min-h-0 flex-1 overflow-auto rounded-lg border">
        {rows.length === 0 ? (
          <p className="p-4 text-center text-xs text-muted-foreground">{t('policies.empty')}</p>
        ) : (
          <table className="w-full text-xs">
            <thead className="sticky top-0 z-10 bg-muted text-left">
              <tr>
                <th className="px-3 py-1.5 font-medium">{t('policies.entity')}</th>
                <th className="px-3 py-1.5 font-medium">{t('policies.ownPolicy')}</th>
                <th className="px-3 py-1.5 font-medium">{t('policies.effective')}</th>
                <th className="px-3 py-1.5 font-medium">{t('policies.updated')}</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((r) => (
                <PolicyRow key={r.entity_code} row={r} canEdit={canEdit} />
              ))}
            </tbody>
          </table>
        )}
      </div>
    </section>
  );
}
