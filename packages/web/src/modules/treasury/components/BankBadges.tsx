/**
 * Status badges of the bank deposit and reconciliation screens (F4). The
 * fictitious-account badge is shared with the reversements (MockAccountBadge).
 */

'use client';

import { useTranslations } from 'next-intl';
import { Badge } from '@/components/ui/badge';
import { cn } from '@/core/utils';
import type { DepositStatus, LineStatus } from '../types/bank';
import { DEPOSIT_STATUS_CLASS, LINE_STATUS_CLASS } from '../utils/bank';

export function DepositStatusBadge({ status, className }: { status: DepositStatus; className?: string }) {
  const t = useTranslations('treasury.deposits');
  return (
    <Badge variant="outline" className={cn('border-transparent text-[11px]', DEPOSIT_STATUS_CLASS[status], className)}>
      {t(`status.${status}`)}
    </Badge>
  );
}

export function LineStatusBadge({ status, className }: { status: LineStatus; className?: string }) {
  const t = useTranslations('treasury.bankReconciliation');
  return (
    <Badge variant="outline" className={cn('border-transparent text-[11px]', LINE_STATUS_CLASS[status], className)}>
      {t(`lineStatus.${status}`)}
    </Badge>
  );
}
