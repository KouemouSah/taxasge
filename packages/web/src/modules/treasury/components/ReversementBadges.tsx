/**
 * Status and fictitious-account badges of the reversement screens (F3).
 */

'use client';

import { useTranslations } from 'next-intl';
import { AlertTriangle } from 'lucide-react';
import { Badge } from '@/components/ui/badge';
import { cn } from '@/core/utils';
import type { ReversementStatus } from '../types/reversement';
import { STATUS_CLASS, isMockAccount } from '../utils/reversement';

export function ReversementStatusBadge({ status, className }: { status: ReversementStatus; className?: string }) {
  const t = useTranslations('treasury.reversements');
  return (
    <Badge variant="outline" className={cn('border-transparent text-[11px]', STATUS_CLASS[status], className)}>
      {t(`status.${status}`)}
    </Badge>
  );
}

/** Visible marker of a MOCK-… placeholder account (never a real transfer target). */
export function MockAccountBadge({ masked, isMock }: { masked: string | null | undefined; isMock?: boolean | null }) {
  const t = useTranslations('treasury.reversements');
  if (!isMockAccount(masked, isMock)) return null;
  return (
    <Badge variant="destructive" className="gap-1 text-[11px]" data-testid="mock-account-badge">
      <AlertTriangle className="h-3 w-3" aria-hidden />
      {t('account.mock')}
    </Badge>
  );
}
